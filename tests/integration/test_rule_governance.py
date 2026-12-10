"""Governed regulatory rules (issue 20)."""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from packages.config import get_settings
from packages.contracts.errors import DomainError
from packages.security.auth import Role, UserContext
from services.claims.db import SessionLocal
from services.claims.models import Claim, RuleApplication, RuleVersion
from services.rules_engine import governance as g
from tests.conftest import auth_headers

NOW = datetime.now(timezone.utc)


def user(role: Role, uid: str | None = None) -> UserContext:
    return UserContext(user_id=uid or f"u-{role.value}-{uuid.uuid4().hex[:6]}", tenant_id="tenant-in-demo", email=f"{role.value}@x.in", name=f"{role.value} person", role=role)


@pytest.fixture()
def db():
    s = SessionLocal()
    yield s
    s.close()


@pytest.fixture()
def rid():
    return f"TEST-RULE-{uuid.uuid4().hex[:8]}"


def draft(db, rid, version="1.0.0", *, maker=None, effective_from=None, payload_extra=None, **kw):
    maker = maker or user(Role.CLAIMS_MANAGER)
    payload = {"rule_id": rid, "version": version, "title": "T", "controls": {"threshold": 50000, **(payload_extra or {})}}
    rv = g.create_draft(db, maker, rule_id=rid, version=version, payload=payload, jurisdiction=kw.pop("jurisdiction", "IN"), source_reference="IRDAI circular",
                        source_version="2024-09", owner="Compliance", title="T", effective_from=effective_from or NOW + timedelta(days=1),
                        change_rationale="Annual regulatory update", **kw)
    return rv, maker


def approve_and_publish(db, rv, *, allow_retroactive=False, now=None):
    a1, a2 = user(Role.AUDITOR), user(Role.ADMIN)
    g.validate_version(db, a1, rv)
    g.approve_version(db, a1, rv)
    g.approve_version(db, a2, rv)
    g.publish_version(db, a2, rv, allow_retroactive=allow_retroactive, now=now)
    db.commit()
    return rv


# --- who can do what ---------------------------------------------------------------------------------------------------

def test_maker_cannot_approve_own_change_and_two_distinct_approvers_are_needed(db, rid):
    rv, maker = draft(db, rid)
    g.validate_version(db, maker, rv)
    admin_maker = UserContext(**{**maker.model_dump(), "role": Role.ADMIN})  # same person, approver-capable role
    with pytest.raises(DomainError, match="Maker-checker"):
        g.approve_version(db, admin_maker, rv)
    a1, a2 = user(Role.AUDITOR), user(Role.ADMIN)
    g.approve_version(db, a1, rv)
    assert rv.status == "validated"  # one approval is not enough
    with pytest.raises(DomainError, match="already approved"):
        g.approve_version(db, a1, rv)
    with pytest.raises(DomainError, match="approved governed"):
        g.publish_version(db, a2, rv)
    g.approve_version(db, a2, rv)
    assert rv.status == "approved" and len(rv.approvals) == 2


def test_unauthorised_roles_are_refused(db, rid):
    with pytest.raises(DomainError):
        draft(db, rid, maker=user(Role.CLAIMS_HANDLER))
    rv, _ = draft(db, rid)
    g.validate_version(db, user(Role.AUDITOR), rv)
    with pytest.raises(DomainError):
        g.approve_version(db, user(Role.CLAIMS_MANAGER), rv)
    with pytest.raises(DomainError):
        g.publish_version(db, user(Role.CLAIMS_HANDLER), rv)


def test_unvalidated_or_changed_after_validation_cannot_be_approved_or_published(db, rid):
    rv, _ = draft(db, rid)
    with pytest.raises(DomainError, match="validation"):
        g.approve_version(db, user(Role.AUDITOR), rv)
    g.validate_version(db, user(Role.AUDITOR), rv)
    rv.payload = {**rv.payload, "controls": {"threshold": 1}}  # edited after validation
    with pytest.raises(DomainError, match="stale|Validation"):
        g.approve_version(db, user(Role.AUDITOR), rv)


def test_failed_regression_check_blocks_approval(db, rid):
    g.register_regression_check(rid, lambda new, old: ["threshold must stay positive"] if new["controls"]["threshold"] <= 0 else [])
    rv, _ = draft(db, rid, payload_extra={"threshold": -5})
    g.validate_version(db, user(Role.AUDITOR), rv)
    assert rv.validation["passed"] is False and "threshold must stay positive" in rv.validation["failures"]
    with pytest.raises(DomainError):
        g.approve_version(db, user(Role.AUDITOR), rv)


def test_change_rationale_and_payload_identity_are_required(db, rid):
    with pytest.raises(DomainError):
        g.create_draft(db, user(Role.CLAIMS_MANAGER), rule_id=rid, version="1", payload={"rule_id": rid, "version": "1", "title": "T"}, jurisdiction="IN",
                       source_reference="s", source_version="1", owner="o", title="T", effective_from=NOW, change_rationale="short")
    with pytest.raises(DomainError, match="must match"):
        g.create_draft(db, user(Role.CLAIMS_MANAGER), rule_id=rid, version="1", payload={"rule_id": "OTHER", "version": "1"}, jurisdiction="IN",
                       source_reference="s", source_version="1", owner="o", title="T", effective_from=NOW, change_rationale="long enough rationale")


# --- resolution --------------------------------------------------------------------------------------------------------

def test_version_in_force_depends_on_the_date(db, rid):
    v1, _ = draft(db, rid, "1.0.0", effective_from=NOW + timedelta(seconds=1), payload_extra={"threshold": 100})
    approve_and_publish(db, v1, allow_retroactive=True, now=NOW)
    v2, _ = draft(db, rid, "2.0.0", effective_from=NOW + timedelta(days=30), payload_extra={"threshold": 200})
    approve_and_publish(db, v2, now=NOW)
    assert v2.status == "scheduled" and v1.status == "superseded" and v1.effective_to == v2.effective_from
    r = lambda d: g.resolve_rule(db, rid, as_of=d).payload["controls"]["threshold"]  # noqa: E731
    assert r(NOW + timedelta(days=5)) == 100
    assert r(NOW + timedelta(days=31)) == 200
    assert r(v2.effective_from - timedelta(microseconds=1)) == 100  # boundary: new version starts exactly at effective_from
    assert r(v2.effective_from) == 200


def test_missing_version_is_deterministic(db, rid):
    with pytest.raises(KeyError):
        g.resolve_rule(db, rid)
    v1, _ = draft(db, rid, effective_from=NOW + timedelta(days=10))
    approve_and_publish(db, v1, now=NOW)
    with pytest.raises(KeyError):
        g.resolve_rule(db, rid, as_of=NOW + timedelta(days=1))  # before the first version existed


def test_publishing_that_would_overlap_or_precede_an_existing_version_is_rejected(db, rid):
    v2, _ = draft(db, rid, "2.0.0", effective_from=NOW + timedelta(days=20))
    approve_and_publish(db, v2, now=NOW)
    earlier, _ = draft(db, rid, "1.5.0", effective_from=NOW + timedelta(days=5))
    with pytest.raises(DomainError, match="Overlaps"):
        approve_and_publish(db, earlier, now=NOW)
    db.rollback()


def test_retroactive_change_needs_explicit_flag_and_old_decisions_keep_their_version(db, rid):
    v1, _ = draft(db, rid, "1.0.0", effective_from=NOW - timedelta(days=60), payload_extra={"threshold": 100})
    with pytest.raises(DomainError, match="retroactive"):
        approve_and_publish(db, v1, now=NOW)
    db.rollback()
    v1, _ = draft(db, rid, "1.0.1", effective_from=NOW - timedelta(days=60), payload_extra={"threshold": 100})
    approve_and_publish(db, v1, allow_retroactive=True, now=NOW)
    resolved_then = g.resolve_rule(db, rid, as_of=NOW)
    claim = db.query(Claim).first()
    app = g.record_rule_application(db, tenant_id=claim.tenant_id, claim_id=claim.id, decision="test", resolved=resolved_then, rule_id=rid, as_of=NOW)
    db.commit()
    v2, _ = draft(db, rid, "2.0.0", effective_from=NOW + timedelta(seconds=1), payload_extra={"threshold": 999})
    approve_and_publish(db, v2, allow_retroactive=True, now=NOW)
    assert g.resolve_rule(db, rid, as_of=NOW + timedelta(days=1)).payload["controls"]["threshold"] == 999
    # Replay of the earlier decision uses the version it actually applied, not today's.
    assert g.replay_payload(db, db.get(RuleApplication, app.id))["controls"]["threshold"] == 100
    g.retire_version(db, user(Role.ADMIN), db.get(RuleVersion, v1.id), rationale="Found to be wrong, retired")
    db.commit()
    assert g.replay_payload(db, db.get(RuleApplication, app.id))["controls"]["threshold"] == 100  # even after retirement


def test_jurisdiction_product_and_tenant_scoping(db, rid):
    base, _ = draft(db, rid, "1.0.0", effective_from=NOW + timedelta(seconds=1), payload_extra={"threshold": 1})
    approve_and_publish(db, base, allow_retroactive=True, now=NOW)
    ev, _ = draft(db, rid, "1.0.1", effective_from=NOW + timedelta(seconds=1), product_scope="EV_POLICY", payload_extra={"threshold": 2})
    approve_and_publish(db, ev, allow_retroactive=True, now=NOW)
    later = NOW + timedelta(hours=1)
    assert g.resolve_rule(db, rid, as_of=later, product="EV_POLICY").payload["controls"]["threshold"] == 2
    assert g.resolve_rule(db, rid, as_of=later, product="PRIVATE_CAR").payload["controls"]["threshold"] == 1  # falls back to "*"
    with pytest.raises(KeyError):
        g.resolve_rule(db, rid, as_of=later, jurisdiction="US")  # jurisdiction mismatch: no cross-jurisdiction fallback
    tenant_rule, _ = draft(db, rid, "1.1.0", effective_from=NOW + timedelta(seconds=1), tenant_scoped=True, payload_extra={"threshold": 3})
    approve_and_publish(db, tenant_rule, allow_retroactive=True, now=NOW)
    assert g.resolve_rule(db, rid, as_of=later, tenant_id="tenant-in-demo").payload["controls"]["threshold"] == 3
    assert g.resolve_rule(db, rid, as_of=later, tenant_id="another-tenant").payload["controls"]["threshold"] == 1


def test_rollback_reactivates_a_previously_approved_version_immediately(db, rid):
    v1, _ = draft(db, rid, "1.0.0", effective_from=NOW - timedelta(days=2), payload_extra={"threshold": 100})
    approve_and_publish(db, v1, allow_retroactive=True, now=NOW - timedelta(days=1))
    v2, _ = draft(db, rid, "2.0.0", effective_from=NOW - timedelta(hours=1), payload_extra={"threshold": 500})
    approve_and_publish(db, v2, allow_retroactive=True, now=NOW)
    assert g.resolve_rule(db, rid).payload["controls"]["threshold"] == 500
    rb = g.rollback_to(db, user(Role.ADMIN), db.get(RuleVersion, v1.id), rationale="v2 miscalculates surveys")
    db.commit()
    assert rb.version == "1.0.0-rollback-1" and rb.status == "published"
    assert g.resolve_rule(db, rid, as_of=datetime.now(timezone.utc) + timedelta(seconds=5)).payload["controls"]["threshold"] == 100
    # Cannot roll back to something that never had approvals.
    unapproved, _ = draft(db, rid, "9.9.9")
    with pytest.raises(DomainError):
        g.rollback_to(db, user(Role.ADMIN), unapproved, rationale="should not be allowed")


# --- demo vs production ------------------------------------------------------------------------------------------------

def test_demo_rules_are_labelled_demo_and_cannot_be_approved(db):
    from services.rules_engine.loader import sync_rules_to_db

    sync_rules_to_db(db)
    demo = db.query(RuleVersion).filter(RuleVersion.origin == "demo_seed").first()
    assert demo is not None and g.trust_label(demo) == "demo"
    with pytest.raises(DomainError):
        g.approve_version(db, user(Role.AUDITOR), demo)


def test_production_never_resolves_demo_or_bundled_rules(db, monkeypatch):
    from services.rules_engine.loader import get_active_rule, sync_rules_to_db

    sync_rules_to_db(db)
    assert get_active_rule(db, "IN-RISK-PROCESSING-2026")  # fine outside production
    monkeypatch.setenv("APP_ENV", "production")
    get_settings.cache_clear()
    try:
        with pytest.raises(g.RuleNotApprovedError):
            get_active_rule(db, "IN-RISK-PROCESSING-2026")
        with pytest.raises(g.RuleNotApprovedError):
            get_active_rule(None, "IN-RISK-PROCESSING-2026")  # no database: the bundled file must not be used either
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()


def test_governed_version_without_complete_approvals_is_never_active(db, rid):
    rv, _ = draft(db, rid, effective_from=NOW - timedelta(days=1))
    rv.status = "published"  # forced directly, bypassing the workflow
    rv.approvals = [{"approver_id": "a", "name": "A", "role": "auditor", "at": NOW.isoformat()}]
    db.commit()
    with pytest.raises(KeyError):
        g.resolve_rule(db, rid, allow_demo=False) if False else g.resolve_rule(db, rid)  # non-production: no governed, no demo, no file -> missing


def test_claims_record_the_rule_version_applied_to_each_decision(client):
    from tests.integration.test_phase3_platform import _new_claim

    _new_claim(client, auth_headers(client, "handler@demo.in"), f"rg-{datetime.now().timestamp()}")
    s = SessionLocal()
    try:
        apps = s.query(RuleApplication).filter(RuleApplication.rule_id == "IN-RISK-PROCESSING-2026").all()
        assert apps and all(a.version and a.content_hash and a.origin in {"demo_seed", "bundled_file", "governed"} for a in apps)
    finally:
        s.close()


# --- API -------------------------------------------------------------------------------------------------------------

def test_api_workflow_end_to_end_and_labels(client):
    mgr, aud, adm = (auth_headers(client, e) for e in ("manager@demo.in", "auditor@demo.in", "admin@demo.in"))
    rid = f"API-RULE-{uuid.uuid4().hex[:8]}"
    body = {"version": "1.0.0", "payload": {"rule_id": rid, "version": "1.0.0", "title": "API rule", "controls": {"x": 1}}, "title": "API rule",
            "source_reference": "Circular 1", "source_version": "v1", "owner": "Compliance", "effective_from": (NOW + timedelta(days=2)).isoformat(),
            "change_rationale": "New circular published"}
    created = client.post(f"/api/v1/rules/{rid}/versions", headers=mgr, json=body)
    assert created.status_code == 200, created.text
    vid = created.json()["id"]
    assert created.json()["trust"] == "draft"
    assert client.post(f"/api/v1/rules/versions/{vid}/validate", headers=aud, json={}).json()["status"] == "validated"
    assert client.post(f"/api/v1/rules/versions/{vid}/approve", headers=mgr, json={}).status_code == 403  # manager cannot approve
    assert client.post(f"/api/v1/rules/versions/{vid}/approve", headers=aud, json={}).status_code == 200
    assert client.post(f"/api/v1/rules/versions/{vid}/publish", headers=adm, json={}).status_code == 409  # only one approval so far
    assert client.post(f"/api/v1/rules/versions/{vid}/approve", headers=adm, json={}).json()["status"] == "approved"
    published = client.post(f"/api/v1/rules/versions/{vid}/publish", headers=adm, json={}).json()
    assert published["status"] == "scheduled" and published["trust"] == "approved_production"
    listing = client.get("/api/v1/rules", headers=mgr).json()["items"]
    assert {r["trust"] for r in listing} >= {"demo", "approved_production"}
    assert client.post(f"/api/v1/rules/{rid}/publish", headers=adm).status_code == 409  # legacy shortcut is closed
