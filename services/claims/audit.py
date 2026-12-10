from __future__ import annotations

import hashlib
import hmac
import json
import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from sqlalchemy.orm import Session

from packages.config import get_settings
from packages.observability.logging import get_correlation_id
from services.claims import audit_guard  # noqa: F401  (registers the append-only ORM guard)
from services.claims.models import AuditCheckpoint, AuditEvent, OutboxEvent

_LOG = logging.getLogger(__name__)


def _hash_payload(data: Any) -> str:
    if data is None:
        return ""
    raw = json.dumps(data, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _naive(dt: datetime) -> datetime:
    """UTC wall-clock time without tzinfo. Converts first, so the value does not depend on the database session timezone."""
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc)
    return dt.replace(tzinfo=None)


def compute_event_hash(event: AuditEvent) -> str:
    """Hash of the event fields plus the previous hash. A change to any field or any earlier event changes this value."""
    created = _naive(event.created_at).isoformat()
    parts = [
        event.prev_event_hash, event.tenant_id, event.claim_id or "", event.actor_id, event.actor_role, event.action,
        event.object_type, event.object_id, event.before_hash, event.after_hash, event.outcome,
        json.dumps(event.details, sort_keys=True, default=str), created,
    ]
    if event.seq is not None:  # pre-sequence events keep their original hash input
        parts.append(f"seq={event.seq}")
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()


def record_audit_event(
    db: Session,
    *,
    tenant_id: str,
    claim_id: Optional[str],
    actor_id: str,
    actor_role: str,
    action: str,
    object_type: str,
    object_id: str,
    before_state: Any = None,
    after_state: Any = None,
    outcome: str = "success",
    details: Optional[dict[str, Any]] = None,
) -> AuditEvent:
    # Sessions here do not autoflush. So the chain head is the newest of: the database head and events still pending in this session.
    # shortcut: this assumes one writer per tenant chain. For many API instances, take a per-tenant lock or a sequence.
    last = (
        db.query(AuditEvent)
        .filter(AuditEvent.tenant_id == tenant_id)
        .order_by(AuditEvent.created_at.desc(), AuditEvent.id.desc())
        .first()
    )
    pending = [o for o in db.new if isinstance(o, AuditEvent) and o.tenant_id == tenant_id]
    if pending:
        newest = max(pending, key=lambda e: e.created_at)
        if last is None or _naive(newest.created_at) >= _naive(last.created_at):
            last = newest
    now = datetime.now(timezone.utc)
    if last is not None:
        last_at = last.created_at if last.created_at.tzinfo else last.created_at.replace(tzinfo=timezone.utc)
        now = max(now, last_at + timedelta(microseconds=1))
    event = AuditEvent(
        seq=((last.seq or 0) + 1) if last is not None else 1,
        prev_event_hash=last.event_hash if last is not None else "",
        created_at=now,
        tenant_id=tenant_id,
        claim_id=claim_id,
        actor_id=actor_id,
        actor_role=actor_role,
        action=action,
        object_type=object_type,
        object_id=object_id,
        before_hash=_hash_payload(before_state),
        after_hash=_hash_payload(after_state),
        correlation_id=get_correlation_id(),
        outcome=outcome,
        details=details or {},
    )
    event.event_hash = compute_event_hash(event)
    db.add(event)
    return event


def _signing_key() -> bytes:
    settings = get_settings()
    return (settings.audit_signing_key or settings.jwt_secret_key).encode("utf-8")


def _checkpoint_message(tenant_id: str, seq: int, head_hash: str, created_at: str) -> bytes:
    return "\x1f".join([tenant_id, str(seq), head_hash, created_at]).encode("utf-8")


def sign_checkpoint(tenant_id: str, seq: int, head_hash: str, created_at: str) -> str:
    return hmac.new(_signing_key(), _checkpoint_message(tenant_id, seq, head_hash, created_at), hashlib.sha256).hexdigest()


def checkpoint_document(cp: AuditCheckpoint) -> dict[str, Any]:
    """Portable form for export to immutable storage (object-lock/WORM bucket or a separate audit account)."""
    return {"tenant_id": cp.tenant_id, "seq": cp.seq, "head_hash": cp.head_hash, "created_at": _naive(cp.created_at).isoformat(), "signature": cp.signature}


def create_audit_checkpoint(db: Session, tenant_id: str) -> dict[str, Any]:
    """Sign the current chain head. The chain is verified first so a tampered chain is never certified."""
    result = verify_audit_chain(db, tenant_id)
    if not result["ok"]:
        raise ValueError(f"Refusing to checkpoint a broken audit chain: {result['reason']}")
    head = (
        db.query(AuditEvent)
        .filter(AuditEvent.tenant_id == tenant_id, AuditEvent.seq.isnot(None))
        .order_by(AuditEvent.seq.desc())
        .first()
    )
    if head is None:
        raise ValueError("No sequenced audit events to checkpoint")
    created = datetime.now(timezone.utc)
    cp = AuditCheckpoint(
        tenant_id=tenant_id, seq=head.seq, head_hash=head.event_hash, created_at=created,
        signature=sign_checkpoint(tenant_id, head.seq or 0, head.event_hash, _naive(created).isoformat()),
    )
    db.add(cp)
    db.flush()
    return checkpoint_document(cp)


def _check_checkpoint(cp: dict[str, Any], by_seq: dict[int, AuditEvent], tenant_id: str) -> Optional[str]:
    expected = sign_checkpoint(cp.get("tenant_id", ""), int(cp.get("seq", -1)), cp.get("head_hash", ""), cp.get("created_at", ""))
    if cp.get("tenant_id") != tenant_id:
        return "Checkpoint belongs to a different tenant."
    if not hmac.compare_digest(expected, str(cp.get("signature", ""))):
        return f"Checkpoint at seq {cp.get('seq')} has an invalid signature."
    ev = by_seq.get(int(cp["seq"]))
    if ev is None:
        return f"Checkpoint at seq {cp['seq']} refers to an event that is missing (deleted or truncated history)."
    if ev.event_hash != cp["head_hash"]:
        return f"Event at seq {cp['seq']} does not match its signed checkpoint (history rewritten or restored from a different state)."
    return None


def verify_audit_chain(db: Session, tenant_id: str, checkpoints: Optional[list[dict[str, Any]]] = None) -> dict[str, Any]:
    """Recompute the chain, check sequence continuity and verify signed checkpoints (stored and any externally supplied).

    Events from before the chain existed have no hash and are counted, not checked.
    """
    events = (
        db.query(AuditEvent)
        .filter(AuditEvent.tenant_id == tenant_id)
        .order_by(AuditEvent.created_at.asc(), AuditEvent.id.asc())
        .all()
    )
    legacy = 0
    checked = 0
    prev = ""
    expected_seq: Optional[int] = None
    by_seq: dict[int, AuditEvent] = {}

    def fail(ev: AuditEvent, reason: str) -> dict[str, Any]:
        _LOG.error("AUDIT_CHAIN_BROKEN tenant=%s event=%s reason=%s", tenant_id, ev.id if ev else None, reason)
        return {"ok": False, "checked": checked, "legacy_unchained": legacy, "broken_at": ev.id if ev else None, "reason": reason}

    for ev in events:
        if not ev.event_hash:
            legacy += 1
            continue
        if ev.prev_event_hash != prev:
            return fail(ev, "Link to the previous event does not match.")
        if compute_event_hash(ev) != ev.event_hash:
            return fail(ev, "Event content does not match its hash.")
        if ev.seq is not None:
            if expected_seq is None and ev.seq != 1:
                return fail(ev, f"Sequence starts at {ev.seq}, expected 1 (earlier events missing).")
            if expected_seq is not None and ev.seq != expected_seq:
                return fail(ev, f"Sequence gap or reorder: expected {expected_seq}, found {ev.seq}.")
            expected_seq = ev.seq + 1
            by_seq[ev.seq] = ev
        elif expected_seq is not None:
            return fail(ev, "Unsequenced event found after sequenced events.")
        prev = ev.event_hash
        checked += 1

    stored = [checkpoint_document(c) for c in db.query(AuditCheckpoint).filter(AuditCheckpoint.tenant_id == tenant_id).all()]
    for cp in [*stored, *(checkpoints or [])]:
        problem = _check_checkpoint(cp, by_seq, tenant_id)
        if problem:
            _LOG.error("AUDIT_CHECKPOINT_MISMATCH tenant=%s reason=%s", tenant_id, problem)
            return {"ok": False, "checked": checked, "legacy_unchained": legacy, "broken_at": None, "reason": problem}
    return {
        "ok": True, "checked": checked, "legacy_unchained": legacy, "head_hash": prev,
        "head_seq": (expected_seq - 1) if expected_seq is not None else None,
        "checkpoints_verified": len(stored) + len(checkpoints or []),
    }


def emit_outbox_event(
    db: Session,
    *,
    tenant_id: str,
    aggregate_id: str,
    event_type: str,
    payload: dict[str, Any],
    idempotency_key: Optional[str] = None,
) -> OutboxEvent:
    key = idempotency_key or f"{event_type}:{aggregate_id}:{uuid.uuid4()}"
    existing = db.query(OutboxEvent).filter(OutboxEvent.idempotency_key == key).first()
    if existing:
        return existing

    evt = OutboxEvent(
        tenant_id=tenant_id,
        aggregate_id=aggregate_id,
        event_type=event_type,
        correlation_id=get_correlation_id(),
        idempotency_key=key,
        payload=payload,
        status="pending",
    )
    db.add(evt)
    return evt
