"""Data-subject requests: access, correction, erasure and grievance, with tracked status and a documented outcome."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy.orm import Session

from packages.config import get_settings
from packages.contracts.errors import DomainError, ErrorCode
from packages.security.auth import Role, UserContext
from services.claims.audit import record_audit_event
from services.claims.models import Claim, Communication, ConsentEvent, Customer, DataSubjectRequest
from services.privacy import retention
from services.privacy.consent import consent_state

REQUEST_TYPES = ("access", "correction", "erasure", "grievance")
STAFF_ROLES = {Role.FNOL_EXECUTIVE, Role.CLAIMS_HANDLER, Role.CLAIMS_MANAGER, Role.ADMIN}
FULFIL_ROLES = {Role.CLAIMS_MANAGER, Role.ADMIN}
CORRECTABLE = {"name", "preferred_language", "preferred_channel"}
OPEN_STATUSES = ("received", "in_review")


def _err(msg: str, status: int = 409, code: ErrorCode = ErrorCode.STATE_CONFLICT) -> DomainError:
    return DomainError(code, msg, status_code=status)


def _audit(db: Session, user: UserContext, action: str, req: DataSubjectRequest, **details) -> None:
    record_audit_event(db, tenant_id=req.tenant_id, claim_id=None, actor_id=user.user_id, actor_role=user.role.value, action=action,
                       object_type="data_subject_request", object_id=req.id, details={"type": req.request_type, **details})


def can_view(user: UserContext, req: DataSubjectRequest) -> bool:
    if req.tenant_id != user.tenant_id:
        return False
    return user.role in STAFF_ROLES or user.role == Role.AUDITOR or (user.role == Role.POLICYHOLDER and user.partner_id == req.customer_id)


def submit(db: Session, user: UserContext, *, customer_id: str, request_type: str, details: Optional[dict] = None) -> DataSubjectRequest:
    if request_type not in REQUEST_TYPES:
        raise _err(f"request_type must be one of {REQUEST_TYPES}", 422, ErrorCode.VALIDATION_ERROR)
    if user.role == Role.POLICYHOLDER:
        if user.partner_id != customer_id:
            raise _err("A policyholder can only raise requests about their own data", 403, ErrorCode.NOT_AUTHORISED)
    elif user.role not in STAFF_ROLES:
        raise _err(f"Role '{user.role.value}' cannot raise data-subject requests", 403, ErrorCode.NOT_AUTHORISED)
    customer = db.get(Customer, customer_id)
    if customer is None or customer.tenant_id != user.tenant_id:
        raise _err("Customer not found", 404, ErrorCode.NOT_FOUND)
    if customer.erased_at is not None:
        raise _err("This data subject has already been erased")
    details = details or {}
    if request_type == "correction" and (details.get("field") not in CORRECTABLE or "value" not in details):
        raise _err(f"A correction needs 'field' (one of {sorted(CORRECTABLE)}) and 'value'", 422, ErrorCode.VALIDATION_ERROR)
    if request_type == "grievance" and len(str(details.get("description", "")).strip()) < 10:
        raise _err("A grievance needs a description", 422, ErrorCode.VALIDATION_ERROR)
    req = DataSubjectRequest(tenant_id=user.tenant_id, customer_id=customer_id, request_type=request_type, details=details, requested_by=user.user_id,
                             due_at=datetime.now(timezone.utc) + timedelta(days=get_settings().dsr_response_days))
    db.add(req)
    db.flush()
    _audit(db, user, "DSR_SUBMITTED", req, customer_id=customer_id, on_behalf=user.role != Role.POLICYHOLDER)
    return req


def _load_open(user: UserContext, req: DataSubjectRequest, what: str) -> None:
    if user.role not in FULFIL_ROLES:
        raise _err(f"Role '{user.role.value}' is not authorised to {what} a data-subject request", 403, ErrorCode.NOT_AUTHORISED)
    if req.tenant_id != user.tenant_id:
        raise _err("Request not found", 404, ErrorCode.NOT_FOUND)
    if req.status not in OPEN_STATUSES:
        raise _err(f"Request is already {req.status}")


def start_review(db: Session, user: UserContext, req: DataSubjectRequest) -> DataSubjectRequest:
    _load_open(user, req, "review")
    req.status, req.handled_by = "in_review", user.user_id
    _audit(db, user, "DSR_IN_REVIEW", req)
    return req


def _close(db: Session, user: UserContext, req: DataSubjectRequest, status: str, outcome: dict, rationale: Optional[str]) -> DataSubjectRequest:
    req.status, req.outcome, req.rationale = status, outcome, rationale
    req.handled_by, req.closed_at = user.user_id, datetime.now(timezone.utc)
    _audit(db, user, f"DSR_{status.upper()}", req, outcome=outcome, rationale=rationale)
    return req


def reject(db: Session, user: UserContext, req: DataSubjectRequest, *, rationale: str) -> DataSubjectRequest:
    _load_open(user, req, "reject")
    if len(rationale.strip()) < 20:
        raise _err("A documented rationale (at least 20 characters) is required to reject a request", 422, ErrorCode.VALIDATION_ERROR)
    return _close(db, user, req, "rejected", {"reason": "rejected_by_reviewer"}, rationale.strip())


def fulfil(db: Session, user: UserContext, req: DataSubjectRequest, *, rationale: str = "") -> DataSubjectRequest:
    _load_open(user, req, "fulfil")
    customer = db.get(Customer, req.customer_id)
    if customer is None:
        raise _err("Customer not found", 404, ErrorCode.NOT_FOUND)
    if req.request_type == "access":
        return _close(db, user, req, "fulfilled", build_access_package(db, customer), rationale or None)
    if req.request_type == "correction":
        field, value = req.details["field"], req.details["value"]
        if field not in CORRECTABLE:
            raise _err("Field is not correctable through this workflow", 422, ErrorCode.VALIDATION_ERROR)
        before = getattr(customer, field)
        setattr(customer, field, value)
        return _close(db, user, req, "fulfilled", {"field": field, "before": before, "after": value}, rationale or None)
    if req.request_type == "grievance":
        if len(rationale.strip()) < 10:
            raise _err("Record the resolution in 'rationale'", 422, ErrorCode.VALIDATION_ERROR)
        return _close(db, user, req, "fulfilled", {"resolution_recorded": True}, rationale.strip())
    return _fulfil_erasure(db, user, req, customer)


def _fulfil_erasure(db: Session, user: UserContext, req: DataSubjectRequest, customer: Customer) -> DataSubjectRequest:
    assessment = retention.assess_erasure(db, req.tenant_id, customer.id)
    if assessment.allowed:
        result = retention.anonymise_customer(db, user, customer, reason="data_subject_erasure")
        return _close(db, user, req, "fulfilled", {"erased": True, **result}, "No statutory retention or legal hold applies.")
    # Statutory retention and legal holds override deletion. Everything that is not required is still stopped.
    retention.withdraw_everything(db, user, customer, source="data_subject_erasure")
    outcome = {"erased": False, "consents_withdrawn": True, "proactive_updates_disabled": True, "retained_because": assessment.blockers}
    return _close(db, user, req, "partially_fulfilled", outcome, "Records kept to meet statutory claim-retention duties or a legal hold; all optional processing stopped.")


def build_access_package(db: Session, customer: Customer) -> dict:
    claims = db.query(Claim).filter(Claim.customer_id == customer.id).all()
    comms = db.query(Communication).filter(Communication.claim_id.in_([c.id for c in claims] or [""])).all()
    events = db.query(ConsentEvent).filter(ConsentEvent.subject_type == "customer", ConsentEvent.subject_id == customer.id).order_by(ConsentEvent.created_at).all()
    return {
        "profile": {"name": customer.name, "phone_masked": customer.phone_masked, "email_masked": customer.email_masked,
                    "preferred_language": customer.preferred_language, "preferred_channel": customer.preferred_channel},
        "consent_now": consent_state(db, "customer", customer.id),
        "consent_history": [{"channel": e.channel, "purpose": e.purpose, "action": e.action, "wording_version": e.wording_version, "source": e.source,
                             "at": e.created_at.isoformat()} for e in events],
        "claims": [{"claim_number": c.claim_number, "status": c.status, "claim_type": c.claim_type, "incident_at": c.incident_at.isoformat() if c.incident_at else None} for c in claims],
        "communications": [{"claim_number": next((c.claim_number for c in claims if c.id == m.claim_id), None), "channel": m.channel, "template_id": m.template_id,
                            "status": m.delivery_status, "lawful_basis": m.lawful_basis, "at": m.created_at.isoformat()} for m in comms],
    }
