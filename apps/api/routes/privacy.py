from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from packages.contracts.errors import DomainError, ErrorCode
from packages.security.auth import INTERNAL_ROLES, Role, UserContext, get_current_user, require_roles
from services.claims.db import get_db
from services.claims.models import ConsentEvent, Customer, DataSubjectRequest, LegalHold, RetentionSchedule
from services.privacy import dsr, retention
from services.privacy.consent import CHANNELS, PURPOSES, consent_state, record_consent

router = APIRouter(prefix="/api/v1/privacy", tags=["privacy"])


def _nf(what: str) -> DomainError:
    return DomainError(ErrorCode.NOT_FOUND, f"{what} not found", status_code=404)


class ConsentRequest(BaseModel):
    customer_id: str
    channel: str
    action: str
    purpose: str = "claim_updates"
    wording_version: str = ""
    source: str = "api"
    evidence_ref: Optional[str] = None


class DsrRequest(BaseModel):
    customer_id: str
    request_type: str
    details: dict = Field(default_factory=dict)


class DsrDecision(BaseModel):
    rationale: str = ""


class ScheduleRequest(BaseModel):
    data_category: str
    retention_days: int
    legal_basis: str
    effective_from: datetime
    jurisdiction: str = "IN"
    action: str = "anonymise"


class HoldRequest(BaseModel):
    scope_type: str
    scope_id: str
    reason: str
    approval_ref: str


class HoldRelease(BaseModel):
    approval_ref: str


def _check_customer_access(user: UserContext, customer_id: str, db: Session) -> Customer:
    c = db.get(Customer, customer_id)
    if c is None or c.tenant_id != user.tenant_id:
        raise _nf("Customer")
    if user.role == Role.POLICYHOLDER and user.partner_id != customer_id:
        raise DomainError(ErrorCode.NOT_AUTHORISED, "You can only act on your own data", status_code=403)
    return c


@router.post("/consent")
def post_consent(body: ConsentRequest, user: UserContext = Depends(require_roles(Role.POLICYHOLDER, *INTERNAL_ROLES)), db: Session = Depends(get_db)):
    _check_customer_access(user, body.customer_id, db)
    ev = record_consent(db, tenant_id=user.tenant_id, action=body.action, channel=body.channel, actor_id=user.user_id, source=f"{body.source}:{user.role.value}",
                        wording_version=body.wording_version, purpose=body.purpose, customer_id=body.customer_id, evidence_ref=body.evidence_ref)
    db.commit()
    return {"id": ev.id, "action": ev.action, "channel": ev.channel, "purpose": ev.purpose, "at": ev.created_at.isoformat(), "state": consent_state(db, "customer", body.customer_id)}


@router.get("/consent/{customer_id}")
def get_consent(customer_id: str, user: UserContext = Depends(require_roles(Role.POLICYHOLDER, *INTERNAL_ROLES)), db: Session = Depends(get_db)):
    _check_customer_access(user, customer_id, db)
    events = db.query(ConsentEvent).filter(ConsentEvent.subject_type == "customer", ConsentEvent.subject_id == customer_id).order_by(ConsentEvent.created_at).all()
    return {
        "customer_id": customer_id, "channels": list(CHANNELS), "purposes": list(PURPOSES), "state": consent_state(db, "customer", customer_id),
        "history": [{"id": e.id, "channel": e.channel, "purpose": e.purpose, "action": e.action, "wording_version": e.wording_version, "source": e.source,
                     "actor_id": e.actor_id, "at": e.created_at.isoformat()} for e in events],
    }


def _ser(r: DataSubjectRequest) -> dict:
    due = r.due_at if r.due_at.tzinfo else r.due_at.replace(tzinfo=timezone.utc)
    return {"id": r.id, "customer_id": r.customer_id, "request_type": r.request_type, "status": r.status, "details": r.details, "outcome": r.outcome,
            "rationale": r.rationale, "due_at": due.isoformat(), "overdue": r.status in dsr.OPEN_STATUSES and due < datetime.now(timezone.utc),
            "created_at": r.created_at.isoformat(), "closed_at": r.closed_at.isoformat() if r.closed_at else None}


def _get_req(db: Session, user: UserContext, req_id: str) -> DataSubjectRequest:
    r = db.get(DataSubjectRequest, req_id)
    if r is None or not dsr.can_view(user, r):
        raise _nf("Request")
    return r


@router.post("/requests")
def submit_request(body: DsrRequest, user: UserContext = Depends(get_current_user), db: Session = Depends(get_db)):
    r = dsr.submit(db, user, customer_id=body.customer_id, request_type=body.request_type, details=body.details)
    db.commit()
    return _ser(r)


@router.get("/requests")
def list_requests(user: UserContext = Depends(get_current_user), db: Session = Depends(get_db)):
    q = db.query(DataSubjectRequest).filter(DataSubjectRequest.tenant_id == user.tenant_id)
    if user.role == Role.POLICYHOLDER:
        q = q.filter(DataSubjectRequest.customer_id == user.partner_id)
    elif user.role not in dsr.STAFF_ROLES and user.role != Role.AUDITOR:
        raise DomainError(ErrorCode.NOT_AUTHORISED, "Not authorised", status_code=403)
    return {"items": [_ser(r) for r in q.order_by(DataSubjectRequest.created_at.desc()).all()]}


@router.get("/requests/{req_id}")
def get_request(req_id: str, user: UserContext = Depends(get_current_user), db: Session = Depends(get_db)):
    return _ser(_get_req(db, user, req_id))


@router.post("/requests/{req_id}/review")
def review_request(req_id: str, user: UserContext = Depends(get_current_user), db: Session = Depends(get_db)):
    r = dsr.start_review(db, user, _get_req(db, user, req_id))
    db.commit()
    return _ser(r)


@router.post("/requests/{req_id}/fulfil")
def fulfil_request(req_id: str, body: DsrDecision, user: UserContext = Depends(get_current_user), db: Session = Depends(get_db)):
    r = dsr.fulfil(db, user, _get_req(db, user, req_id), rationale=body.rationale)
    db.commit()
    return _ser(r)


@router.post("/requests/{req_id}/reject")
def reject_request(req_id: str, body: DsrDecision, user: UserContext = Depends(get_current_user), db: Session = Depends(get_db)):
    r = dsr.reject(db, user, _get_req(db, user, req_id), rationale=body.rationale)
    db.commit()
    return _ser(r)


def _ser_sched(s: RetentionSchedule) -> dict:
    return {"id": s.id, "data_category": s.data_category, "jurisdiction": s.jurisdiction, "retention_days": s.retention_days, "action": s.action,
            "legal_basis": s.legal_basis, "effective_from": s.effective_from.isoformat(), "status": s.status, "maker_id": s.maker_id, "approved_by": s.approved_by}


@router.get("/retention/schedules")
def list_schedules(user: UserContext = Depends(require_roles(*INTERNAL_ROLES)), db: Session = Depends(get_db)):
    rows = db.query(RetentionSchedule).filter(RetentionSchedule.tenant_id == user.tenant_id).order_by(RetentionSchedule.created_at.desc()).all()
    return {"items": [_ser_sched(s) for s in rows]}


@router.post("/retention/schedules")
def propose_schedule(body: ScheduleRequest, user: UserContext = Depends(require_roles(*INTERNAL_ROLES)), db: Session = Depends(get_db)):
    s = retention.propose_schedule(db, user, **body.model_dump())
    db.commit()
    return _ser_sched(s)


@router.post("/retention/schedules/{schedule_id}/approve")
def approve_schedule(schedule_id: str, user: UserContext = Depends(require_roles(*INTERNAL_ROLES)), db: Session = Depends(get_db)):
    s = db.get(RetentionSchedule, schedule_id)
    if s is None or s.tenant_id != user.tenant_id:
        raise _nf("Retention schedule")
    retention.approve_schedule(db, user, s)
    db.commit()
    return _ser_sched(s)


@router.post("/retention/sweep")
def sweep(user: UserContext = Depends(require_roles(*INTERNAL_ROLES)), db: Session = Depends(get_db)):
    out = retention.run_retention_sweep(db, user)
    db.commit()
    return out


@router.post("/legal-holds")
def place_hold(body: HoldRequest, user: UserContext = Depends(require_roles(*INTERNAL_ROLES)), db: Session = Depends(get_db)):
    h = retention.place_hold(db, user, **body.model_dump())
    db.commit()
    return {"id": h.id, "scope_type": h.scope_type, "scope_id": h.scope_id, "placed_by": h.placed_by}


@router.post("/legal-holds/{hold_id}/release")
def release_hold(hold_id: str, body: HoldRelease, user: UserContext = Depends(require_roles(*INTERNAL_ROLES)), db: Session = Depends(get_db)):
    h = db.get(LegalHold, hold_id)
    if h is None or h.tenant_id != user.tenant_id:
        raise _nf("Legal hold")
    retention.release_hold(db, user, h, approval_ref=body.approval_ref)
    db.commit()
    return {"id": h.id, "released_at": h.released_at.isoformat() if h.released_at else None}
