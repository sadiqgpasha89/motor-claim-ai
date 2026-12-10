"""Signed model release approvals and the production model monitor (issue 22)."""
from __future__ import annotations

import copy
import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from packages.config import get_settings
from services.agent_runtime.gateway import ModelGateway, ModelOutageError
from services.claims.db import SessionLocal
from services.claims.models import Approval, Claim, Customer, FraudAlert
from services.evaluation import model_monitor as mon
from services.evaluation import release as rel
from tests.conftest import auth_headers

TENANT = "tenant-in-demo"
NOW = datetime.now(timezone.utc)


@pytest.fixture()
def approver():
    priv, pub = rel.generate_keypair()
    return {"id": "alice", "role": "auditor", "private": priv, "approvers": {"alice": {"id": "alice", "name": "Alice", "role": "auditor", "public_key": pub}}}


def manifest(provider="anthropic", verdict=rel.PASSING_VERDICT, **binding_overrides):
    b = {**rel.current_binding(provider), **binding_overrides}
    return {"release_id": f"{provider}-{uuid.uuid4().hex[:6]}", "binding": b, "prompt_versions": rel.prompt_versions(),
            "evidence": {"gate_verdict": verdict, "metrics": {"triage": {"tier_accuracy": 1.0}}, "calibration": {"damage_assessment": {"confidence_ece": 0.1}},
                         "cohorts": {"language": {}}, "open_known_gaps": {}}}


def sign(approver, m, decision="approved", at=None, **kw):
    return rel.sign_record(decision=decision, manifest=m, approver_id=kw.get("approver_id", approver["id"]), approver_role=kw.get("role", approver["role"]),
                           private_key_b64=approver["private"], decided_at=at or NOW)


def test_stub_needs_no_approval_but_a_live_model_does(monkeypatch):
    assert rel.provider_is_enabled("stub")
    status = rel.release_status("anthropic", records=[], approvers={})
    assert not status["approved"] and status["rollback_ready"] is False
    monkeypatch.setenv("AI_PROVIDER_MODE", "anthropic")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-not-real")
    get_settings.cache_clear()
    try:
        with pytest.raises(rel.ModelNotApprovedError):
            rel.assert_model_release_approved(get_settings())
        with pytest.raises(ModelOutageError):  # agents then fall back to the human route
            ModelGateway.generate_structured_summary(task="t", facts={})
        from apps.api.main import create_app

        with pytest.raises(rel.ModelNotApprovedError):
            create_app()
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()


def test_valid_signed_approval_enables_exactly_that_model_and_prompt_set(approver):
    rec = sign(approver, manifest())
    assert rel.verify_record(rec, approver["approvers"]) == []
    st = rel.release_status("anthropic", records=[rec], approvers=approver["approvers"])
    assert st["approved"] and st["evaluation_current"] and st["approver_id"] == "alice"
    assert not rel.release_status("gemini", records=[rec], approvers=approver["approvers"])["approved"]  # another model is not covered
    other_prompts = copy.deepcopy(rec)
    other_prompts["manifest"]["binding"]["prompt_fingerprint"] = "0" * 16
    assert not rel.release_status("anthropic", records=[sign(approver, other_prompts["manifest"])], approvers=approver["approvers"])["approved"]  # a changed prompt set needs a new approval


@pytest.mark.parametrize("mutate,expected", [
    (lambda m: m["evidence"].update(gate_verdict="RELEASE BLOCKED"), "gate did not pass"),
    (lambda m: m["evidence"].pop("calibration"), "calibration"),
    (lambda m: m["evidence"].pop("cohorts"), "cohorts"),
])
def test_approval_needs_passing_gate_and_complete_evidence(approver, mutate, expected):
    m = manifest()
    mutate(m)
    assert any(expected in p for p in rel.verify_record(sign(approver, m), approver["approvers"]))


def test_tampering_unregistered_keys_and_wrong_roles_are_rejected(approver):
    rec = sign(approver, manifest())
    tampered = copy.deepcopy(rec)
    tampered["manifest"]["binding"]["model_id"] = "something-else"
    assert any("signature" in p for p in rel.verify_record(tampered, approver["approvers"]))
    assert any("not registered" in p for p in rel.verify_record(sign(approver, manifest(), approver_id="mallory"), approver["approvers"]))
    other_priv, _ = rel.generate_keypair()
    forged = rel.sign_record(decision="approved", manifest=manifest(), approver_id="alice", approver_role="auditor", private_key_b64=other_priv)
    assert any("signature" in p for p in rel.verify_record(forged, approver["approvers"]))
    handler = {"bob": {"id": "bob", "role": "claims_handler", "public_key": approver["approvers"]["alice"]["public_key"]}}
    assert any("role" in p for p in rel.verify_record(sign(approver, manifest(), approver_id="bob", role="claims_handler"), handler))
    st = rel.release_status("anthropic", records=[tampered], approvers=approver["approvers"])
    assert not st["approved"] and st["invalid_records"] == 1


def test_revocation_rolls_back_and_the_previous_approval_is_the_rollback_target(approver):
    first = manifest()
    first["binding"]["prompt_fingerprint"] = "a" * 16
    second = manifest()
    second["binding"]["prompt_fingerprint"] = "b" * 16
    r1 = sign(approver, first, at=NOW - timedelta(days=2))
    r2 = sign(approver, second, at=NOW - timedelta(days=1))
    # second prompt set is the one live now
    live = rel.current_binding("anthropic")["prompt_fingerprint"]
    second["binding"]["prompt_fingerprint"] = live
    r2 = sign(approver, second, at=NOW - timedelta(days=1))
    st = rel.release_status("anthropic", records=[r1, r2], approvers=approver["approvers"])
    assert st["approved"] and st["rollback_ready"] and st["rollback_target"]["prompt_fingerprint"] == "a" * 16
    revoke = sign(approver, second, decision="revoked", at=NOW)
    st = rel.release_status("anthropic", records=[r1, r2, revoke], approvers=approver["approvers"])
    assert not st["approved"] and st["revoked"]


def test_changed_datasets_make_the_evaluation_stale_but_do_not_switch_the_model_off(approver):
    rec = sign(approver, manifest(dataset_hash="f" * 64))
    st = rel.release_status("anthropic", records=[rec], approvers=approver["approvers"])
    assert st["approved"] and st["evaluation_current"] is False


def test_cli_verifies_the_committed_records():
    from evals.release import main

    assert main(["verify"]) == 0  # none are committed yet, and none may be invalid
    json.loads(rel.RELEASES_PATH.read_text())


def test_real_manifest_carries_dataset_version_models_metrics_calibration_and_cohorts():
    from evals.release import build_manifest

    m = build_manifest("anthropic")
    assert m["binding"]["dataset_hash"] and m["binding"]["prompt_fingerprint"] and m["binding"]["model_id"] == "claude-sonnet-4"
    ev = m["evidence"]
    assert ev["gate_verdict"] == rel.PASSING_VERDICT and ev["metrics"] and ev["calibration"] and set(ev["cohorts"]) >= {"language", "vehicle_energy", "severity"}
    assert len(m["prompt_versions"]) == 12


# --- monitor ------------------------------------------------------------------------------------------------------------

@pytest.fixture()
def db():
    s = SessionLocal()
    yield s
    s.rollback()
    s.close()


def _claim(db, *, ev=False, lang="en-IN", status="UNDER_REVIEW", tier="MEDIUM", created=None):
    cust = Customer(tenant_id=TENANT, name="x", phone_token=uuid.uuid4().hex[:12], phone_masked="", email_masked="", preferred_language=lang)
    db.add(cust)
    db.flush()
    c = Claim(tenant_id=TENANT, claim_number=f"CLM-M-{uuid.uuid4().hex[:8]}", customer_id=cust.id, status=status, incident_at=NOW, incident_location="x",
              incident_description="x", policy_number_input="p", vehicle_reg_input="v", ev_battery_impacted=ev, risk_tier=tier, created_at=created or NOW)
    db.add(c)
    db.flush()
    return c


def test_fraud_false_positive_rate_is_measured_by_cohort_and_outliers_flagged(db):
    ev_claims = [_claim(db, ev=True) for _ in range(6)]
    std = [_claim(db, ev=False) for _ in range(6)]
    for c in ev_claims:
        db.add(FraudAlert(tenant_id=TENANT, claim_id=c.id, indicator_code="X", title="t", evidence_summary="e", benign_explanation="b", recommended_action="r", status="dismissed"))
    for i, c in enumerate(std):
        db.add(FraudAlert(tenant_id=TENANT, claim_id=c.id, indicator_code="X", title="t", evidence_summary="e", benign_explanation="b", recommended_action="r",
                          status="confirmed" if i < 5 else "dismissed"))
    db.add(FraudAlert(tenant_id=TENANT, claim_id=std[0].id, indicator_code="Y", title="t", evidence_summary="e", benign_explanation="b", recommended_action="r", status="investigating"))
    db.flush()
    rep = mon.fraud_disposition_report(db, TENANT)
    ev_row = rep["by_cohort"]["vehicle_energy"]["ev"]
    assert ev_row["rate_pct"] == 100.0 and ev_row["judged"] and rep["by_cohort"]["vehicle_energy"]["non_ev"]["rate_pct"] < 50
    assert any("vehicle_energy=ev" in a for a in rep["alerts"])
    assert "cannot reject a claim" in rep["policy"]


def test_small_cohorts_are_reported_but_not_judged(db):
    c = _claim(db, lang="hi-IN")
    db.add(FraudAlert(tenant_id=TENANT, claim_id=c.id, indicator_code="X", title="t", evidence_summary="e", benign_explanation="b", recommended_action="r", status="dismissed"))
    db.flush()
    row = mon.fraud_disposition_report(db, TENANT)["by_cohort"]["language"]["hi-IN"]
    assert row["judged"] is False


def test_overrides_by_cohort(db):
    claims = [_claim(db, ev=True) for _ in range(6)]
    for c in claims:
        db.add(Approval(tenant_id=TENANT, claim_id=c.id, action_type="settlement_approval", maker_user_id="m", decision="rejected"))
    db.flush()
    rep = mon.override_report(db, TENANT)
    assert rep["by_cohort"]["vehicle_energy"]["ev"]["rate_pct"] == 100.0 and rep["overridden"] >= 6


def test_psi_flags_a_shifted_risk_mix_and_needs_enough_data(db):
    from collections import Counter

    assert mon.population_stability_index(Counter(LOW=50, HIGH=50), Counter(LOW=50, HIGH=50)) == 0.0
    assert mon.population_stability_index(Counter(LOW=80, HIGH=20), Counter(LOW=20, HIGH=80)) > mon.DRIFT_ALERT
    for _ in range(25):
        _claim(db, tier="LOW", created=NOW - timedelta(days=45))
        _claim(db, tier="HIGH", created=NOW - timedelta(days=5))
    rep = mon.drift_report(db, TENANT)
    assert rep["status"] == "drift" and rep["alerts"]


def test_monitor_endpoints(client):
    mgr = auth_headers(client, "manager@demo.in")
    rep = client.get("/api/v1/operations/model-monitor", headers=mgr)
    assert rep.status_code == 200, rep.text
    body = rep.json()
    assert {"release", "fraud_dispositions", "human_overrides", "drift", "alerts"} <= set(body)
    assert client.get("/api/v1/operations/model-release", headers=mgr).json()["provider"] == "stub"
    assert client.get("/api/v1/operations/model-monitor", headers=auth_headers(client, "policyholder@demo.in")).status_code == 403
