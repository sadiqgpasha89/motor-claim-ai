"""Consent ledger: explicit, purpose-specific, timestamped opt-in and withdrawal.

The ledger (ConsentEvent) is the source of truth. The boolean flags on Customer are a cached projection of it.
Nothing is consented by default: a channel is allowed only when the newest event for it (or for all channels) is a grant.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy.orm import Session

from packages.contracts.errors import DomainError, ErrorCode
from services.claims.models import Claim, ConsentEvent, Customer

CHANNELS = ("whatsapp", "sms", "email")
PURPOSES = ("claim_updates", "service_feedback", "marketing")
DEFAULT_PURPOSE = "claim_updates"
_FLAG = {"whatsapp": "consent_whatsapp", "sms": "consent_sms", "email": "consent_email"}

# Notices a regulated insurer must give whatever the customer's marketing choices are. They may go by e-mail or in the portal only;
# WhatsApp and SMS always need an opt-in.
LEGAL_OBLIGATION_TEMPLATES = {"FNOL_ACKNOWLEDGEMENT", "FNOL_MULTILINGUAL_ACK", "ADVERSE_DECISION_NOTICE", "GRIEVANCE_ACKNOWLEDGEMENT"}
VITAL_INTEREST_TEMPLATES = {"EV_SAFETY_INSTRUCTION"}


@dataclass(frozen=True)
class ConsentDecision:
    allowed: bool
    basis: str  # consent | legal_obligation | vital_interest | service_portal | none
    reason: str
    event_id: Optional[str] = None


def _err(msg: str, status: int = 422) -> DomainError:
    return DomainError(ErrorCode.VALIDATION_ERROR, msg, status_code=status)


def _events(db: Session, subject_type: str, subject_id: str, purpose: str) -> list[ConsentEvent]:
    rows = db.query(ConsentEvent).filter(
        ConsentEvent.subject_type == subject_type, ConsentEvent.subject_id == subject_id, ConsentEvent.purpose == purpose
    ).all()
    pending = [o for o in db.new if isinstance(o, ConsentEvent) and o.subject_type == subject_type and o.subject_id == subject_id and o.purpose == purpose]
    seen = {e.id for e in rows}
    return rows + [e for e in pending if e.id not in seen]


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def current_consent(db: Session, subject_type: str, subject_id: str, channel: str, purpose: str = DEFAULT_PURPOSE) -> ConsentDecision:
    relevant = [e for e in _events(db, subject_type, subject_id, purpose) if e.channel in (channel, "*")]
    if not relevant:
        return ConsentDecision(False, "none", f"No recorded opt-in for {channel} / {purpose}")
    newest = max(relevant, key=lambda e: (_aware(e.created_at), e.id))
    if newest.action == "granted":
        return ConsentDecision(True, "consent", "Opt-in on record", newest.id)
    return ConsentDecision(False, "none", f"Consent withdrawn on {_aware(newest.created_at).date().isoformat()}", newest.id)


def decide_dispatch(db: Session, *, claim: Optional[Claim], channel: str, template_id: str, purpose: str = DEFAULT_PURPOSE) -> ConsentDecision:
    """Whether a message on this channel may leave the system right now, and on which lawful basis."""
    if channel == "portal":
        return ConsentDecision(True, "service_portal", "In-app message; nothing is pushed to the customer's devices")
    if template_id in VITAL_INTEREST_TEMPLATES:
        return ConsentDecision(True, "vital_interest", "Safety instruction")
    if channel == "email" and template_id in LEGAL_OBLIGATION_TEMPLATES:
        return ConsentDecision(True, "legal_obligation", "Statutory claim notice")
    if channel not in CHANNELS or claim is None:
        return ConsentDecision(False, "none", f"No lawful basis to send on channel '{channel}'")
    if claim.customer_id:
        customer = db.get(Customer, claim.customer_id)
        if customer is not None and customer.erased_at is not None:
            return ConsentDecision(False, "none", "Data subject has been erased")
        return current_consent(db, "customer", claim.customer_id, channel, purpose)
    return current_consent(db, "claim", claim.id, channel, purpose)


def record_consent(
    db: Session, *, tenant_id: str, action: str, channel: str, actor_id: str, source: str, wording_version: str = "",
    purpose: str = DEFAULT_PURPOSE, customer_id: Optional[str] = None, claim_id: Optional[str] = None, evidence_ref: Optional[str] = None,
) -> ConsentEvent:
    if action not in ("granted", "withdrawn"):
        raise _err("action must be 'granted' or 'withdrawn'")
    if purpose not in PURPOSES:
        raise _err(f"purpose must be one of {PURPOSES}")
    if channel != "*" and channel not in CHANNELS:
        raise _err(f"channel must be one of {CHANNELS}")
    if channel == "*" and action == "granted":
        raise _err("A grant must name a single channel")
    if action == "granted" and not wording_version.strip():
        raise _err("An opt-in must record the wording/template version shown to the customer")
    if not source.strip():
        raise _err("The source of the consent event is required")
    if bool(customer_id) == bool(claim_id):
        raise _err("Give exactly one of customer_id or claim_id")
    customer = db.get(Customer, customer_id) if customer_id else None
    if customer_id and (customer is None or customer.tenant_id != tenant_id):
        raise DomainError(ErrorCode.NOT_FOUND, "Customer not found", status_code=404)
    if customer is not None and customer.erased_at is not None:
        raise DomainError(ErrorCode.STATE_CONFLICT, "The data subject has been erased; consent cannot be recorded", status_code=409)
    ev = ConsentEvent(
        tenant_id=tenant_id, subject_type="customer" if customer_id else "claim", subject_id=customer_id or claim_id, channel=channel,
        purpose=purpose, action=action, wording_version=wording_version.strip(), source=source.strip()[:48], actor_id=actor_id, evidence_ref=evidence_ref,
        created_at=datetime.now(timezone.utc),
    )
    db.add(ev)
    db.flush()
    if purpose == DEFAULT_PURPOSE:
        _sync_flags(db, ev, customer)
    return ev


def _sync_flags(db: Session, ev: ConsentEvent, customer: Optional[Customer]) -> None:
    value = ev.action == "granted"
    channels = CHANNELS if ev.channel == "*" else (ev.channel,)
    if customer is not None:
        for ch in channels:
            setattr(customer, _FLAG[ch], value)
        if "whatsapp" in channels:
            customer.whatsapp_consent_updated_at = ev.created_at
        if not value and ev.channel == "*":
            customer.proactive_updates_enabled = False
        if "whatsapp" in channels and not value:
            for c in db.query(Claim).filter(Claim.customer_id == customer.id).all():
                c.whatsapp_consent = False
    elif ev.subject_type == "claim" and "whatsapp" in channels:
        claim = db.get(Claim, ev.subject_id)
        if claim is not None:
            claim.whatsapp_consent = value


def consent_state(db: Session, subject_type: str, subject_id: str, purpose: str = DEFAULT_PURPOSE) -> dict:
    return {ch: current_consent(db, subject_type, subject_id, ch, purpose).allowed for ch in CHANNELS}
