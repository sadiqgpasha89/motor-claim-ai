"""Retention schedules, legal holds, and the actions they drive (redaction and anonymisation).

Safe by default: a data category with no approved, effective schedule is kept, and anything under a legal hold is kept.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from sqlalchemy.orm import Session

from packages.contracts.errors import DomainError, ErrorCode
from packages.security.auth import Role, UserContext
from services.claims.audit import record_audit_event
from services.claims.models import Claim, Communication, Customer, LegalHold, RetentionSchedule
from services.privacy.consent import record_consent

CATEGORIES = ("claim_record", "communications")
ACTIONS = ("anonymise", "redact")
MAKER_ROLES = {Role.ADMIN, Role.CLAIMS_MANAGER}
APPROVER_ROLES = {Role.ADMIN, Role.AUDITOR}
HOLD_ROLES = {Role.ADMIN, Role.LEGAL_TP, Role.CLAIMS_MANAGER}
TERMINAL_CLAIM_STATUSES = ("CLOSED", "REJECTED", "WITHDRAWN", "CANCELLED", "DECLINED_PARTIAL")


def _err(msg: str, status: int = 409, code: ErrorCode = ErrorCode.STATE_CONFLICT) -> DomainError:
    return DomainError(code, msg, status_code=status)


def _need(user: UserContext, roles: set[Role], what: str) -> None:
    if user.role not in roles:
        raise _err(f"Role '{user.role.value}' is not authorised to {what}", 403, ErrorCode.NOT_AUTHORISED)


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _audit(db: Session, user: UserContext, action: str, obj_type: str, obj_id: str, **details) -> None:
    record_audit_event(db, tenant_id=user.tenant_id, claim_id=None, actor_id=user.user_id, actor_role=user.role.value, action=action,
                       object_type=obj_type, object_id=obj_id, details=details)


# --- schedules --------------------------------------------------------------------------------------------------------------

def propose_schedule(db: Session, user: UserContext, *, data_category: str, retention_days: int, legal_basis: str, effective_from: datetime,
                     jurisdiction: str = "IN", action: str = "anonymise") -> RetentionSchedule:
    _need(user, MAKER_ROLES, "propose a retention schedule")
    if data_category not in CATEGORIES or action not in ACTIONS:
        raise _err(f"data_category must be one of {CATEGORIES} and action one of {ACTIONS}", 422, ErrorCode.VALIDATION_ERROR)
    if retention_days < 1 or len(legal_basis.strip()) < 10:
        raise _err("retention_days must be positive and a legal basis (statute or policy reference) is required", 422, ErrorCode.VALIDATION_ERROR)
    s = RetentionSchedule(tenant_id=user.tenant_id, data_category=data_category, jurisdiction=jurisdiction, retention_days=retention_days, action=action,
                          legal_basis=legal_basis.strip(), effective_from=_aware(effective_from), maker_id=user.user_id)
    db.add(s)
    db.flush()
    _audit(db, user, "RETENTION_SCHEDULE_PROPOSED", "retention_schedule", s.id, data_category=data_category, retention_days=retention_days)
    return s


def approve_schedule(db: Session, user: UserContext, schedule: RetentionSchedule) -> RetentionSchedule:
    _need(user, APPROVER_ROLES, "approve a retention schedule")
    if schedule.tenant_id != user.tenant_id:
        raise _err("Retention schedule not found", 404, ErrorCode.NOT_FOUND)
    if schedule.status != "draft":
        raise _err("Only a draft schedule can be approved")
    if schedule.maker_id == user.user_id:
        raise _err("Maker-checker: the author of a retention schedule cannot approve it", 403, ErrorCode.NOT_AUTHORISED)
    schedule.status, schedule.approved_by, schedule.approved_at = "approved", user.user_id, datetime.now(timezone.utc)
    db.flush()
    _audit(db, user, "RETENTION_SCHEDULE_APPROVED", "retention_schedule", schedule.id, data_category=schedule.data_category)
    return schedule


def effective_schedule(db: Session, tenant_id: str, category: str, *, jurisdiction: str = "IN", as_of: Optional[datetime] = None) -> Optional[RetentionSchedule]:
    as_of = _aware(as_of or datetime.now(timezone.utc))
    rows = db.query(RetentionSchedule).filter(
        RetentionSchedule.tenant_id == tenant_id, RetentionSchedule.data_category == category, RetentionSchedule.jurisdiction == jurisdiction,
        RetentionSchedule.status == "approved",
    ).all()
    rows = [r for r in rows if _aware(r.effective_from) <= as_of]
    return max(rows, key=lambda r: _aware(r.effective_from)) if rows else None


# --- legal holds ------------------------------------------------------------------------------------------------------------

def place_hold(db: Session, user: UserContext, *, scope_type: str, scope_id: str, reason: str, approval_ref: str) -> LegalHold:
    _need(user, HOLD_ROLES, "place a legal hold")
    if scope_type not in ("customer", "claim"):
        raise _err("scope_type must be 'customer' or 'claim'", 422, ErrorCode.VALIDATION_ERROR)
    if len(reason.strip()) < 10 or not approval_ref.strip():
        raise _err("A reason and the reference of the written approval are required", 422, ErrorCode.VALIDATION_ERROR)
    target: Any = db.get(Customer if scope_type == "customer" else Claim, scope_id)
    if target is None or target.tenant_id != user.tenant_id:
        raise _err("Hold target not found", 404, ErrorCode.NOT_FOUND)
    h = LegalHold(tenant_id=user.tenant_id, scope_type=scope_type, scope_id=scope_id, reason=reason.strip(), placed_by=user.user_id, approved_by=approval_ref.strip()[:64])
    db.add(h)
    db.flush()
    _audit(db, user, "LEGAL_HOLD_PLACED", "legal_hold", h.id, scope_type=scope_type, scope_id=scope_id, approval_ref=approval_ref)
    return h


def release_hold(db: Session, user: UserContext, hold: LegalHold, *, approval_ref: str) -> LegalHold:
    _need(user, HOLD_ROLES, "release a legal hold")
    if hold.tenant_id != user.tenant_id:
        raise _err("Legal hold not found", 404, ErrorCode.NOT_FOUND)
    if hold.released_at is not None:
        raise _err("Hold already released")
    if not approval_ref.strip():
        raise _err("The reference of the written approval is required", 422, ErrorCode.VALIDATION_ERROR)
    hold.released_by, hold.released_at = user.user_id, datetime.now(timezone.utc)
    db.flush()
    _audit(db, user, "LEGAL_HOLD_RELEASED", "legal_hold", hold.id, approval_ref=approval_ref)
    return hold


def active_holds_for_customer(db: Session, tenant_id: str, customer_id: str) -> list[LegalHold]:
    claim_ids = [c.id for c in db.query(Claim.id).filter(Claim.customer_id == customer_id).all()]
    q = db.query(LegalHold).filter(LegalHold.tenant_id == tenant_id, LegalHold.released_at.is_(None))
    return [h for h in q.all() if (h.scope_type == "customer" and h.scope_id == customer_id) or (h.scope_type == "claim" and h.scope_id in claim_ids)]


def claim_is_held(db: Session, tenant_id: str, claim: Claim) -> bool:
    for h in db.query(LegalHold).filter(LegalHold.tenant_id == tenant_id, LegalHold.released_at.is_(None)).all():
        if (h.scope_type == "claim" and h.scope_id == claim.id) or (h.scope_type == "customer" and h.scope_id == claim.customer_id):
            return True
    return False


# --- erasure eligibility and actions ----------------------------------------------------------------------------------------

@dataclass
class ErasureAssessment:
    allowed: bool
    blockers: list[str] = field(default_factory=list)


def assess_erasure(db: Session, tenant_id: str, customer_id: str, *, now: Optional[datetime] = None) -> ErasureAssessment:
    now = _aware(now or datetime.now(timezone.utc))
    blockers: list[str] = []
    for h in active_holds_for_customer(db, tenant_id, customer_id):
        blockers.append(f"Legal hold {h.id} ({h.scope_type}): {h.reason[:80]}")
    schedule = effective_schedule(db, tenant_id, "claim_record", as_of=now)
    for c in db.query(Claim).filter(Claim.tenant_id == tenant_id, Claim.customer_id == customer_id).all():
        if c.status not in TERMINAL_CLAIM_STATUSES:
            blockers.append(f"Claim {c.claim_number} is still open ({c.status})")
        elif schedule is None:
            blockers.append(f"Claim {c.claim_number}: no approved retention schedule, so the claim record is kept")
        elif _aware(c.updated_at) + timedelta(days=schedule.retention_days) > now:
            blockers.append(f"Claim {c.claim_number} must be kept until {(_aware(c.updated_at) + timedelta(days=schedule.retention_days)).date().isoformat()} ({schedule.legal_basis[:80]})")
    return ErasureAssessment(not blockers, blockers)


def withdraw_everything(db: Session, user: UserContext, customer: Customer, *, source: str) -> None:
    record_consent(db, tenant_id=customer.tenant_id, action="withdrawn", channel="*", actor_id=user.user_id, source=source, customer_id=customer.id)
    for purpose in ("service_feedback", "marketing"):
        record_consent(db, tenant_id=customer.tenant_id, action="withdrawn", channel="*", actor_id=user.user_id, source=source, customer_id=customer.id, purpose=purpose)
    customer.proactive_updates_enabled = False


def anonymise_customer(db: Session, user: UserContext, customer: Customer, *, reason: str) -> dict:
    withdraw_everything(db, user, customer, source=reason)
    customer.name = "ERASED SUBJECT"
    customer.phone_token = f"ERASED-{customer.id[:8]}"
    customer.phone_masked = ""
    customer.email_masked = ""
    customer.erased_at = datetime.now(timezone.utc)
    claims = db.query(Claim).filter(Claim.customer_id == customer.id).all()
    redacted = 0
    for c in claims:
        c.driver_name = ""
        c.driver_licence_ref = ""
        redacted += _redact_claim_communications(db, c)
    _audit(db, user, "CUSTOMER_ANONYMISED", "customer", customer.id, reason=reason, claims=len(claims), communications_redacted=redacted)
    return {"claims_scrubbed": len(claims), "communications_redacted": redacted}


def _redact_claim_communications(db: Session, claim: Claim, *, before: Optional[datetime] = None) -> int:
    n = 0
    q = db.query(Communication).filter(Communication.claim_id == claim.id, Communication.redacted_at.is_(None))
    for comm in q.all():
        if before is not None and _aware(comm.created_at) > before:
            continue
        comm.subject, comm.body, comm.context_summary = "[redacted]", "[redacted]", None
        comm.redacted_at = datetime.now(timezone.utc)
        n += 1
    return n


def run_retention_sweep(db: Session, user: UserContext, *, now: Optional[datetime] = None) -> dict:
    """Apply approved schedules. Held records and categories without an approved schedule are never touched."""
    _need(user, {Role.ADMIN}, "run the retention sweep")
    now = _aware(now or datetime.now(timezone.utc))
    out = {"communications_redacted": 0, "customers_anonymised": 0, "skipped_on_hold": 0}
    comm_sched = effective_schedule(db, user.tenant_id, "communications", as_of=now)
    if comm_sched is not None:
        cutoff = now - timedelta(days=comm_sched.retention_days)
        for c in db.query(Claim).filter(Claim.tenant_id == user.tenant_id).all():
            if claim_is_held(db, user.tenant_id, c):
                out["skipped_on_hold"] += 1
                continue
            out["communications_redacted"] += _redact_claim_communications(db, c, before=cutoff)
    if effective_schedule(db, user.tenant_id, "claim_record", as_of=now) is not None:
        for cust in db.query(Customer).filter(Customer.tenant_id == user.tenant_id, Customer.erased_at.is_(None)).all():
            if not db.query(Claim).filter(Claim.customer_id == cust.id).first():
                continue  # no claim history: nothing to expire against
            a = assess_erasure(db, user.tenant_id, cust.id, now=now)
            if a.allowed:
                anonymise_customer(db, user, cust, reason="retention_expiry")
                out["customers_anonymised"] += 1
            elif any(b.startswith("Legal hold") for b in a.blockers):
                out["skipped_on_hold"] += 1
    _audit(db, user, "RETENTION_SWEEP_RUN", "retention_sweep", user.tenant_id, **out)
    return out
