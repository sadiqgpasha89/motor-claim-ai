"""Consent, data-subject requests, retention and legal holds (issue 21)."""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from apps.api.schemas import FNOLCreateRequest
from packages.contracts.errors import DomainError
from packages.security.auth import Role, UserContext
from services.claims.db import SessionLocal
from services.claims.models import Claim, Communication, ConsentEvent, Customer, LegalHold
from services.privacy import dsr, retention
from services.privacy.consent import current_consent, record_consent
from tests.conftest import auth_headers

TENANT = "tenant-in-demo"
NOW = datetime.now(timezone.utc)


def user(role: Role, uid: str | None = None, partner_id: str | None = None) -> UserContext:
    return UserContext(user_id=uid or f"u-{role.value}-{uuid.uuid4().hex[:6]}", tenant_id=TENANT, email=f"{role.value}@x.in", name=role.value, role=role, partner_id=partner_id)


@pytest.fixture()
def db():
    s = SessionLocal()
    yield s
    s.rollback()
    s.close()


def make_customer(db) -> Customer:
    c = Customer(tenant_id=TENANT, name="Test Person", phone_token=f"TOK-{uuid.uuid4().hex[:8]}", phone_masked="******1111", email_masked="te***@x.in")
    db.add(c)
    db.flush()
    return c


def make_claim(db, customer: Customer | None, status: str = "CLOSED", age_days: int = 0) -> Claim:
    c = Claim(tenant_id=TENANT, claim_number=f"CLM-T-{uuid.uuid4().hex[:8]}", customer_id=customer.id if customer else None, status=status,
              incident_location="Pune", incident_description="test", policy_number_input="P", vehicle_reg_input="MH12AB1234", driver_name="Driver One",
              driver_licence_ref="DL-123", incident_at=NOW)
    db.add(c)
    db.flush()
    c.updated_at = NOW - timedelta(days=age_days)
    db.flush()
    return c


def send(db, claim: Claim, channel: str, template: str = "SURVEYOR_APPOINTED", status: str = "sent_mock") -> Communication:
    m = Communication(tenant_id=TENANT, claim_id=claim.id, channel=channel, template_id=template, subject="s", body="b", delivery_status=status)
    db.add(m)
    db.flush()
    return m


def grant(db, cust, channel, **kw):
    return record_consent(db, tenant_id=TENANT, action="granted", channel=channel, actor_id="u1", source="test", wording_version="v1", customer_id=cust.id, **kw)


def approved_schedule(db, category: str, days: int, *, effective_from=None):
    s = retention.propose_schedule(db, user(Role.ADMIN, "maker"), data_category=category, retention_days=days, legal_basis="Insurance Act record-keeping",
                                   effective_from=effective_from or NOW - timedelta(days=1000))
    retention.approve_schedule(db, user(Role.AUDITOR, "checker"), s)
    return s


# --- defaults and ledger --------------------------------------------------------------------------------------------------

def test_nothing_is_consented_by_default(db):
    c = make_customer(db)
    assert (c.consent_whatsapp, c.consent_sms, c.consent_email) == (False, False, False)
    assert FNOLCreateRequest.model_fields["whatsapp_consent"].default is False
    for ch in ("whatsapp", "sms", "email"):
        assert current_consent(db, "customer", c.id, ch).allowed is False


def test_opt_in_needs_wording_source_and_a_single_channel(db):
    c = make_customer(db)
    with pytest.raises(DomainError):
        record_consent(db, tenant_id=TENANT, action="granted", channel="whatsapp", actor_id="u", source="x", customer_id=c.id)  # no wording version
    with pytest.raises(DomainError):
        record_consent(db, tenant_id=TENANT, action="granted", channel="*", actor_id="u", source="x", wording_version="v1", customer_id=c.id)
    with pytest.raises(DomainError):
        record_consent(db, tenant_id=TENANT, action="granted", channel="whatsapp", actor_id="u", source=" ", wording_version="v1", customer_id=c.id)
    ev = grant(db, c, "whatsapp", evidence_ref="form-17")
    assert ev.wording_version == "v1" and ev.created_at is not None and c.consent_whatsapp is True and c.whatsapp_consent_updated_at is not None
    assert c.consent_sms is False  # purpose- and channel-specific


def test_consent_is_purpose_specific(db):
    c = make_customer(db)
    grant(db, c, "email")
    assert current_consent(db, "customer", c.id, "email", "claim_updates").allowed
    assert not current_consent(db, "customer", c.id, "email", "marketing").allowed


def test_withdrawal_for_all_channels_wins_over_earlier_grants(db):
    c = make_customer(db)
    for ch in ("whatsapp", "sms", "email"):
        grant(db, c, ch)
    record_consent(db, tenant_id=TENANT, action="withdrawn", channel="*", actor_id="u", source="customer_call", customer_id=c.id)
    assert not any(current_consent(db, "customer", c.id, ch).allowed for ch in ("whatsapp", "sms", "email"))
    assert (c.consent_whatsapp, c.consent_sms, c.consent_email, c.proactive_updates_enabled) == (False, False, False, False)
    grant(db, c, "email")  # a later, fresh opt-in is valid again
    assert current_consent(db, "customer", c.id, "email").allowed and not current_consent(db, "customer", c.id, "sms").allowed


# --- send-time guard ------------------------------------------------------------------------------------------------------

def test_no_message_leaves_without_consent_or_another_lawful_basis(db):
    c = make_customer(db)
    cl = make_claim(db, c)
    for ch in ("whatsapp", "sms", "email"):
        m = send(db, cl, ch)
        assert m.delivery_status == "blocked_no_consent" and m.consent_verified is False and m.lawful_basis is None
        assert "consent_block" in m.context_summary
    assert send(db, cl, "portal").lawful_basis == "service_portal"
    assert send(db, cl, "email", "FNOL_ACKNOWLEDGEMENT").lawful_basis == "legal_obligation"  # statutory notice
    assert send(db, cl, "whatsapp", "FNOL_ACKNOWLEDGEMENT").delivery_status == "blocked_no_consent"  # but never over WhatsApp without opt-in
    assert send(db, cl, "sms", "EV_SAFETY_INSTRUCTION").lawful_basis == "vital_interest"


def test_valid_opt_in_allows_dispatch_and_is_recorded_on_the_message(db):
    c = make_customer(db)
    cl = make_claim(db, c)
    ev = grant(db, c, "whatsapp")
    m = send(db, cl, "whatsapp")
    assert m.delivery_status == "sent_mock" and m.lawful_basis == "consent" and m.consent_event_id == ev.id


def test_withdrawal_blocks_queued_and_retried_messages(db):
    c = make_customer(db)
    cl = make_claim(db, c)
    grant(db, c, "whatsapp")
    queued = send(db, cl, "whatsapp", status="pending_human_review")  # held for approval, not sent yet
    retry = send(db, cl, "whatsapp", status="failed_retry")
    record_consent(db, tenant_id=TENANT, action="withdrawn", channel="whatsapp", actor_id="u", source="stop_keyword", customer_id=c.id)
    for m in (queued, retry):
        m.delivery_status = "sent_mock"  # approval / retry succeeds at the provider
        db.flush()
        assert m.delivery_status == "blocked_no_consent", m.template_id


def test_claim_without_customer_uses_claim_level_consent(db):
    cl = make_claim(db, None)
    assert send(db, cl, "whatsapp").delivery_status == "blocked_no_consent"
    record_consent(db, tenant_id=TENANT, action="granted", channel="whatsapp", actor_id="u", source="fnol:web", wording_version="fnol-form-v1", claim_id=cl.id)
    assert cl.whatsapp_consent is True
    assert send(db, cl, "whatsapp").delivery_status == "sent_mock"


def test_fnol_records_a_consent_event_only_when_the_customer_opted_in():
    from fastapi.testclient import TestClient

    from apps.api.main import app

    with TestClient(app) as client:
        hdr = auth_headers(client, "policyholder@demo.in")
        base = {"policy_number": "POL-IN-DEMO-2026-1001", "vehicle_reg": "MH12AB1234", "incident_location": "Pune", "incident_description": "Rear ended at a signal"}
        before = SessionLocal().query(ConsentEvent).count()
        assert client.post("/api/v1/claims/intimations", headers={**hdr, "Idempotency-Key": uuid.uuid4().hex}, json=base).status_code in (200, 201)
        assert SessionLocal().query(ConsentEvent).count() == before  # default: no opt-in recorded
        r = client.post("/api/v1/claims/intimations", headers={**hdr, "Idempotency-Key": uuid.uuid4().hex}, json={**base, "whatsapp_consent": True, "consent_wording_version": "wa-v2"})
        assert r.status_code in (200, 201), r.text
        last = SessionLocal().query(ConsentEvent).order_by(ConsentEvent.created_at.desc()).first()
        assert last.wording_version == "wa-v2" and last.source.startswith("fnol:")


# --- data-subject requests ------------------------------------------------------------------------------------------------

def test_policyholder_can_only_raise_requests_about_themselves(db):
    mine, other = make_customer(db), make_customer(db)
    ph = user(Role.POLICYHOLDER, partner_id=mine.id)
    req = dsr.submit(db, ph, customer_id=mine.id, request_type="access")
    assert req.status == "received" and req.due_at > NOW + timedelta(days=29)
    with pytest.raises(DomainError):
        dsr.submit(db, ph, customer_id=other.id, request_type="access")
    with pytest.raises(DomainError):
        dsr.submit(db, user(Role.SURVEYOR), customer_id=mine.id, request_type="access")
    with pytest.raises(DomainError):
        dsr.submit(db, ph, customer_id=mine.id, request_type="correction", details={"field": "phone_token", "value": "x"})
    assert not dsr.can_view(user(Role.POLICYHOLDER, partner_id=other.id), req)


def test_access_request_returns_data_consents_and_messages(db):
    c = make_customer(db)
    cl = make_claim(db, c)
    grant(db, c, "email")
    send(db, cl, "email")
    r = dsr.submit(db, user(Role.CLAIMS_HANDLER), customer_id=c.id, request_type="access")
    with pytest.raises(DomainError):  # handlers can raise but not fulfil
        dsr.fulfil(db, user(Role.CLAIMS_HANDLER), r)
    dsr.fulfil(db, user(Role.CLAIMS_MANAGER), r)
    pkg = r.outcome
    assert r.status == "fulfilled" and r.closed_at is not None
    assert pkg["consent_now"]["email"] is True and pkg["claims"][0]["claim_number"] == cl.claim_number
    assert pkg["communications"][0]["lawful_basis"] == "consent" and pkg["consent_history"][0]["wording_version"] == "v1"
    with pytest.raises(DomainError):
        dsr.fulfil(db, user(Role.CLAIMS_MANAGER), r)  # already closed


def test_correction_changes_only_allowed_fields_and_keeps_before_after(db):
    c = make_customer(db)
    r = dsr.submit(db, user(Role.POLICYHOLDER, partner_id=c.id), customer_id=c.id, request_type="correction", details={"field": "name", "value": "Corrected Name"})
    dsr.fulfil(db, user(Role.ADMIN), r)
    assert c.name == "Corrected Name" and r.outcome == {"field": "name", "before": "Test Person", "after": "Corrected Name"}


def test_rejection_needs_a_documented_rationale(db):
    c = make_customer(db)
    r = dsr.submit(db, user(Role.POLICYHOLDER, partner_id=c.id), customer_id=c.id, request_type="grievance", details={"description": "Message sent after I opted out"})
    with pytest.raises(DomainError):
        dsr.reject(db, user(Role.CLAIMS_MANAGER), r, rationale="no")
    dsr.reject(db, user(Role.CLAIMS_MANAGER), r, rationale="Duplicate of request already resolved last week.")
    assert r.status == "rejected" and r.rationale.startswith("Duplicate")


def test_erasure_is_partial_while_a_claim_is_open_or_within_statutory_retention(db):
    c = make_customer(db)
    open_claim = make_claim(db, c, status="UNDER_REVIEW")
    grant(db, c, "whatsapp")
    r = dsr.submit(db, user(Role.POLICYHOLDER, partner_id=c.id), customer_id=c.id, request_type="erasure")
    dsr.fulfil(db, user(Role.CLAIMS_MANAGER), r)
    assert r.status == "partially_fulfilled" and r.outcome["erased"] is False
    assert any("still open" in b for b in r.outcome["retained_because"])
    assert c.erased_at is None and c.name == "Test Person"  # identity kept for the statutory record
    assert c.consent_whatsapp is False and not current_consent(db, "customer", c.id, "whatsapp").allowed  # but all optional processing stopped
    assert open_claim.driver_name == "Driver One"


def test_erasure_after_retention_expiry_anonymises_everything_personal(db):
    c = make_customer(db)
    cl = make_claim(db, c, status="CLOSED", age_days=400)
    send(db, cl, "portal")
    approved_schedule(db, "claim_record", 365)
    r = dsr.submit(db, user(Role.POLICYHOLDER, partner_id=c.id), customer_id=c.id, request_type="erasure")
    dsr.fulfil(db, user(Role.CLAIMS_MANAGER), r)
    db.flush()
    assert r.status == "fulfilled" and r.outcome["erased"] is True
    assert c.name == "ERASED SUBJECT" and c.phone_masked == "" and c.erased_at is not None
    assert cl.driver_name == "" and cl.driver_licence_ref == ""
    comm = db.query(Communication).filter(Communication.claim_id == cl.id).first()
    assert comm.body == "[redacted]" and comm.redacted_at is not None
    assert send(db, cl, "email").delivery_status == "blocked_no_consent"
    with pytest.raises(DomainError):
        record_consent(db, tenant_id=TENANT, action="granted", channel="email", actor_id="u", source="x", wording_version="v", customer_id=c.id)


def test_legal_hold_overrides_erasure_and_is_audited(db):
    c = make_customer(db)
    cl = make_claim(db, c, status="CLOSED", age_days=900)
    approved_schedule(db, "claim_record", 365)
    hold = retention.place_hold(db, user(Role.LEGAL_TP), scope_type="claim", scope_id=cl.id, reason="Litigation pending in consumer court", approval_ref="LEGAL-2026-07")
    r = dsr.submit(db, user(Role.POLICYHOLDER, partner_id=c.id), customer_id=c.id, request_type="erasure")
    dsr.fulfil(db, user(Role.ADMIN), r)
    assert r.status == "partially_fulfilled" and any("Legal hold" in b for b in r.outcome["retained_because"]) and c.erased_at is None
    retention.release_hold(db, user(Role.LEGAL_TP), hold, approval_ref="LEGAL-2026-09")
    assert retention.assess_erasure(db, TENANT, c.id).allowed
    with pytest.raises(DomainError):
        retention.place_hold(db, user(Role.CLAIMS_HANDLER), scope_type="claim", scope_id=cl.id, reason="Litigation pending in consumer court", approval_ref="x")
    with pytest.raises(DomainError):
        retention.place_hold(db, user(Role.LEGAL_TP), scope_type="claim", scope_id=cl.id, reason="short", approval_ref="")


# --- retention schedules --------------------------------------------------------------------------------------------------

def test_schedules_need_maker_checker_and_are_effective_dated(db):
    maker = user(Role.ADMIN, "same-person")
    s = retention.propose_schedule(db, maker, data_category="communications", retention_days=90, legal_basis="Privacy policy section 7", effective_from=NOW - timedelta(days=1))
    with pytest.raises(DomainError):
        retention.approve_schedule(db, user(Role.ADMIN, "same-person"), s)
    with pytest.raises(DomainError):
        retention.approve_schedule(db, user(Role.CLAIMS_HANDLER), s)
    assert retention.effective_schedule(db, TENANT, "communications") is None  # a draft is never applied
    retention.approve_schedule(db, user(Role.AUDITOR), s)
    assert retention.effective_schedule(db, TENANT, "communications").id == s.id
    future = approved_schedule(db, "communications", 30, effective_from=NOW + timedelta(days=60))
    assert retention.effective_schedule(db, TENANT, "communications").id == s.id  # the new schedule has not started yet
    assert retention.effective_schedule(db, TENANT, "communications", as_of=NOW + timedelta(days=61)).id == future.id
    with pytest.raises(DomainError):
        retention.propose_schedule(db, maker, data_category="claim_record", retention_days=0, legal_basis="x", effective_from=NOW)


def test_sweep_redacts_expired_communications_but_never_held_or_unscheduled_data(db):
    admin = user(Role.ADMIN)
    c = make_customer(db)
    held_claim, free_claim = make_claim(db, c), make_claim(db, make_customer(db))
    old_free, old_held = send(db, free_claim, "portal"), send(db, held_claim, "portal")
    for m in (old_free, old_held):
        m.created_at = NOW - timedelta(days=200)
    recent = send(db, free_claim, "portal")
    db.flush()
    assert retention.run_retention_sweep(db, admin)["communications_redacted"] == 0  # no approved schedule: keep everything
    approved_schedule(db, "communications", 90)
    retention.place_hold(db, user(Role.LEGAL_TP), scope_type="claim", scope_id=held_claim.id, reason="Regulator enquiry on this claim", approval_ref="LEGAL-1")
    out = retention.run_retention_sweep(db, admin)
    assert out["communications_redacted"] >= 1 and out["skipped_on_hold"] >= 1
    assert old_free.redacted_at is not None and old_held.redacted_at is None and recent.redacted_at is None
    with pytest.raises(DomainError):
        retention.run_retention_sweep(db, user(Role.CLAIMS_HANDLER))


def test_sweep_anonymises_customers_whose_claims_have_expired(db):
    c = make_customer(db)
    make_claim(db, c, status="CLOSED", age_days=800)
    approved_schedule(db, "claim_record", 365)
    out = retention.run_retention_sweep(db, user(Role.ADMIN))
    assert out["customers_anonymised"] >= 1 and c.erased_at is not None


# --- API ------------------------------------------------------------------------------------------------------------------

def test_api_consent_and_dsr_flow(client):
    ph, mgr, aud, adm = (auth_headers(client, e) for e in ("policyholder@demo.in", "manager@demo.in", "auditor@demo.in", "admin@demo.in"))
    cid = "cust-demo-01"
    assert client.post("/api/v1/privacy/consent", headers=ph, json={"customer_id": cid, "channel": "sms", "action": "granted"}).status_code == 422  # no wording
    assert client.post("/api/v1/privacy/consent", headers=ph, json={"customer_id": "cust-demo-02", "channel": "sms", "action": "withdrawn"}).status_code == 403
    ok = client.post("/api/v1/privacy/consent", headers=ph, json={"customer_id": cid, "channel": "sms", "action": "granted", "wording_version": "sms-v1"})
    assert ok.status_code == 200 and ok.json()["state"]["sms"] is True
    assert client.post("/api/v1/privacy/consent", headers=ph, json={"customer_id": cid, "channel": "*", "action": "withdrawn"}).json()["state"] == {"whatsapp": False, "sms": False, "email": False}
    assert len(client.get(f"/api/v1/privacy/consent/{cid}", headers=ph).json()["history"]) >= 2

    created = client.post("/api/v1/privacy/requests", headers=ph, json={"customer_id": cid, "request_type": "access"})
    assert created.status_code == 200, created.text
    rid = created.json()["id"]
    assert client.get(f"/api/v1/privacy/requests/{rid}", headers=ph).json()["status"] == "received"
    assert client.post(f"/api/v1/privacy/requests/{rid}/fulfil", headers=ph, json={}).status_code == 403
    assert client.post(f"/api/v1/privacy/requests/{rid}/review", headers=mgr).json()["status"] == "in_review"
    done = client.post(f"/api/v1/privacy/requests/{rid}/fulfil", headers=mgr, json={}).json()
    assert done["status"] == "fulfilled" and done["outcome"]["profile"]["name"]
    assert any(r["id"] == rid for r in client.get("/api/v1/privacy/requests", headers=ph).json()["items"])

    sched = client.post("/api/v1/privacy/retention/schedules", headers=adm, json={"data_category": "communications", "retention_days": 365, "legal_basis": "Privacy policy section 7",
                                                                                  "effective_from": (NOW + timedelta(days=30)).isoformat()})
    assert sched.status_code == 200 and sched.json()["status"] == "draft"
    sid = sched.json()["id"]
    assert client.post(f"/api/v1/privacy/retention/schedules/{sid}/approve", headers=adm).status_code == 403  # maker cannot approve
    assert client.post(f"/api/v1/privacy/retention/schedules/{sid}/approve", headers=aud).json()["status"] == "approved"
