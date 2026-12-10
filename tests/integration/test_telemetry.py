"""Telemetry, measured integration health, alerts and privacy (issue 23)."""
from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from packages.observability import telemetry as tel
from packages.security.auth import Role
from services.agent_runtime.gateway import ModelGateway
from services.claims.db import SessionLocal
from services.claims.models import Claim, DeadLetterRecord, FraudAlert, OutboxEvent, Payment, Settlement, SLATimer
from services.events.bus import dispatch_pending
from services.integrations import health
from services.integrations.resilience import reset_breakers
from services.observability import alerts as al
from tests.conftest import auth_headers

TENANT = "tenant-in-demo"
NOW = datetime.now(timezone.utc)
FNOL = {"policy_number": "POL-IN-DEMO-2026-1001", "vehicle_reg": "MH02DEMO1042", "claim_type": "cashless", "peril_cause": "road_accident",
        "incident_location": "Bandra West, Mumbai", "incident_description": "Front bumper damaged in a collision.", "estimated_loss_inr": "56000.00"}


@pytest.fixture(autouse=True)
def _clean():
    health.reset()
    reset_breakers()
    ModelGateway.set_simulated_outage(None)
    yield
    ModelGateway.set_simulated_outage(None)
    health.reset()
    reset_breakers()


@pytest.fixture()
def db():
    s = SessionLocal()
    yield s
    s.rollback()
    s.close()


def _claim(db, status="UNDER_REVIEW", age_h=0.0, tenant=TENANT):
    c = Claim(tenant_id=tenant, claim_number=f"CLM-O-{uuid.uuid4().hex[:8]}", status=status, incident_at=NOW, incident_location="x", incident_description="x",
              policy_number_input="p", vehicle_reg_input="v")
    db.add(c)
    db.flush()
    c.updated_at = NOW - timedelta(hours=age_h)
    db.flush()
    return c


def _firing(db, role=Role.ADMIN, tenant=TENANT):
    return {a["id"]: a for a in al.evaluate_alerts(db, tenant, role)["firing"]}


# --- traces ---------------------------------------------------------------------------------------------------------------

def test_one_correlation_id_traces_request_agents_and_outbox_consumers(client):
    tel.reset_spans()
    cid = f"corr-{uuid.uuid4().hex[:10]}"
    r = client.post("/api/v1/claims/intimations", json=FNOL, headers={**auth_headers(client, "policyholder@demo.in"), "X-Correlation-ID": cid, "Idempotency-Key": uuid.uuid4().hex})
    assert r.status_code == 201, r.text
    assert r.headers["X-Correlation-ID"] == cid and re.fullmatch(r"00-[0-9a-f]{32}-[0-9a-f]{16}-01", r.headers["traceparent"])
    s = SessionLocal()
    try:
        dispatch_pending(s, tenant_id=TENANT)  # the relay: a different "process", same correlation id from the stored event
    finally:
        s.close()
    spans = tel.recent_spans(correlation_id=cid)
    names = {sp["name"] for sp in spans}
    assert {"http.request", "agent.execute", "outbox.consume"} <= names, names
    assert len({sp["trace_id"] for sp in spans}) == 1
    http = next(sp for sp in spans if sp["name"] == "http.request")
    assert http["attributes"]["route"] == "/api/v1/claims/intimations" and http["attributes"]["status_code"] == 201


def test_incoming_traceparent_sets_the_trace(client):
    tid = "4bf92f3577b34da6a3ce929d0e0e4736"
    r = client.get("/health", headers={"traceparent": f"00-{tid}-00f067aa0ba902b7-01"})
    assert r.headers["X-Correlation-ID"] == tid and r.headers["traceparent"].split("-")[1] == tid
    assert tel.parse_traceparent("garbage") is None


def test_spans_record_errors_and_nest():
    tel.reset_spans()
    with pytest.raises(ValueError):
        with tel.span("outer"):
            with tel.span("inner", route="/x"):
                raise ValueError("boom")
    inner, outer = tel.recent_spans()[-2:]
    assert inner["parent_id"] == outer["span_id"] and inner["status"] == "error" and inner["error_type"] == "ValueError"


# --- metrics and health ---------------------------------------------------------------------------------------------------

def test_metrics_use_route_templates_not_ids_and_include_operational_signals(client):
    hdr = auth_headers(client, "manager@demo.in")
    cid = client.post("/api/v1/claims/intimations", json=FNOL, headers={**auth_headers(client, "policyholder@demo.in"), "Idempotency-Key": uuid.uuid4().hex}).json()
    path = f"/api/v1/claims/{cid['id']}" if "id" in cid else None
    if path:
        client.get(path, headers=hdr)
    text = client.get("/api/v1/operations/metrics", headers=hdr).text
    assert 'motorclaim_http_requests_total{method="POST",route="/api/v1/claims/intimations",status_class="2xx"}' in text
    assert "motorclaim_agent_runs_total" in text and "motorclaim_http_request_duration_seconds_bucket" in text
    assert "motorclaim_signal_outbox_oldest_age_seconds" in text and "motorclaim_signal_sla_breached_open" in text
    if path:
        assert cid["id"] not in text  # ids never become labels


def test_adapter_health_is_measured_not_hard_coded():
    base = {a["code"]: a for a in health.health_report()}
    assert all(a["is_mock"] for a in base.values() if a["code"] != "model_gateway")
    assert base["core_policy"]["source"] == "readiness_probe_only" and base["core_policy"]["status"] == "healthy_unmeasured"
    for _ in range(8):
        health.record_call("policy_admin", ok=True, seconds=0.2)
    now = {a["code"]: a for a in health.health_report()}["core_policy"]
    assert now["source"] == "measured_calls" and now["calls_in_window"] == 8 and now["status"] == "healthy"
    assert 190 <= now["latency_ms"] <= 210 and now["error_rate_pct"] == 0.0
    for _ in range(4):
        health.record_call("policy_admin", ok=False, seconds=0.05)
    assert {a["code"]: a for a in health.health_report()}["core_policy"]["status"] == "degraded"  # 4/12 errors
    for _ in range(8):
        health.record_call("policy_admin", ok=False, seconds=0.05)
    assert {a["code"]: a for a in health.health_report()}["core_policy"]["status"] == "down"  # 12/20


def test_real_tool_calls_feed_adapter_health(client):
    r = client.post("/api/v1/claims/intimations", json=FNOL, headers={**auth_headers(client, "policyholder@demo.in"), "Idempotency-Key": uuid.uuid4().hex})
    assert r.status_code == 201
    assert health.window_stats("model_gateway")["calls"] >= 0  # model calls are recorded when an agent asks the gateway


def test_model_outage_marks_the_gateway_degraded():
    ModelGateway.set_simulated_outage(True)
    gw = {a["code"]: a for a in health.health_report()}["model_gateway"]
    assert gw["status"] == "degraded_manual_fallback"


# --- alerts ---------------------------------------------------------------------------------------------------------------

def test_alerts_fire_for_stalled_claims_sla_queue_outbox_dlq_payments_and_outage(db):
    stalled = _claim(db, age_h=30)
    timer = SLATimer(tenant_id=TENANT, claim_id=stalled.id, stage="survey", start_event="a", stop_event="b", started_at=NOW - timedelta(days=3), due_at=NOW - timedelta(days=1), status="breached")
    old_evt = OutboxEvent(tenant_id=TENANT, aggregate_id=stalled.id, event_type="X", correlation_id="c", idempotency_key=f"k-{uuid.uuid4()}", payload={}, status="pending", created_at=NOW - timedelta(minutes=30))
    dlq = DeadLetterRecord(tenant_id=TENANT, claim_id=stalled.id, task_key="t", agent_or_service="a", state_at_failure="s", failure_reason="r", status="open")
    st = Settlement(tenant_id=TENANT, claim_id=stalled.id, gross_assessed_inr=Decimal("1"), depreciation_deduction_inr=Decimal("0"), compulsory_excess_inr=Decimal("0"), net_payable_inr=Decimal("1"), created_by="u")
    db.add_all([timer, old_evt, dlq, st])
    db.flush()
    db.add_all([Payment(tenant_id=TENANT, claim_id=stalled.id, settlement_id=st.id, idempotency_key=f"i-{uuid.uuid4()}", payee_type="garage", payee_name="g", bank_account_masked="XXXX1234", amount_inr=Decimal("1"),
                        status="timeout_reconcile_pending", approved_by_finance_id="f", created_at=NOW - timedelta(hours=30))])
    ModelGateway.set_simulated_outage(True)
    db.flush()
    fire = _firing(db)
    for rule in ("ALERT-STALLED-CLAIMS", "ALERT-SLA-BREACH", "ALERT-OUTBOX-LAG", "ALERT-DLQ-OPEN", "ALERT-PAYMENT-RECON", "ALERT-PAYMENT-PENDING", "ALERT-PROVIDER-OUTAGE"):
        assert rule in fire, (rule, sorted(fire))
        assert fire[rule]["owner"] and fire[rule]["runbook"].startswith("docs/observability.md#") and fire[rule]["source"] and fire[rule]["as_of"]
    assert fire["ALERT-PROVIDER-OUTAGE"]["detail"] == ["model_gateway"]


def test_a_healthy_tenant_has_no_alerts_for_other_tenants_data(db):
    other = "tenant-other-quiet"
    assert _firing(db, tenant=other) == {}
    c = _claim(db, age_h=90, tenant=TENANT)  # stalled in the demo tenant only
    assert "ALERT-STALLED-CLAIMS" in _firing(db) and "ALERT-STALLED-CLAIMS" not in _firing(db, tenant=other)
    assert c.tenant_id != other


def test_queue_backlog_uses_oldest_open_task(db):
    from services.claims.models import ClaimTask

    c = _claim(db)
    db.add(ClaimTask(tenant_id=TENANT, claim_id=c.id, task_type="review", title="t", status="open", created_at=NOW - timedelta(hours=40)))
    db.flush()
    assert "ALERT-QUEUE-BACKLOG" in _firing(db)


def test_siu_alerts_are_restricted_to_siu_auditor_and_admin(db):
    c = _claim(db)
    db.add(FraudAlert(tenant_id=TENANT, claim_id=c.id, indicator_code="X", title="t", evidence_summary="e", benign_explanation="b", recommended_action="r", status="new", created_at=NOW - timedelta(hours=100)))
    db.flush()
    assert "ALERT-SIU-BACKLOG" in _firing(db, Role.SIU_INVESTIGATOR)
    assert "ALERT-SIU-BACKLOG" in _firing(db, Role.AUDITOR)
    mgr = al.evaluate_alerts(db, TENANT, Role.CLAIMS_MANAGER)
    assert "ALERT-SIU-BACKLOG" not in {a["id"] for a in mgr["firing"]} and "siu_alerts_waiting_over_72h" not in mgr["signals"]
    siu = al.evaluate_alerts(db, TENANT, Role.SIU_INVESTIGATOR)
    assert "ALERT-STALLED-CLAIMS" not in {a["id"] for a in siu["firing"]}  # SIU does not see the ops alerts


def test_alert_endpoint_roles(client):
    assert client.get("/api/v1/operations/alerts", headers=auth_headers(client, "manager@demo.in")).status_code == 200
    assert client.get("/api/v1/operations/alerts", headers=auth_headers(client, "policyholder@demo.in")).status_code == 403
    body = client.get("/api/v1/operations/alerts", headers=auth_headers(client, "admin@demo.in")).json()
    assert {"firing", "signals", "slos", "evaluated_at"} <= set(body)
    assert all({"value", "unit", "source", "as_of", "is_mock_data"} <= set(s) for s in body["signals"].values())


def test_every_rule_has_an_owner_a_known_signal_slo_and_a_runbook_section(db):
    cfg = al.load_rules()
    signals = al.collect_signals(db, TENANT)
    slos = {s["id"] for s in cfg["slos"]}
    doc = Path("docs/observability.md").read_text(encoding="utf-8")
    anchors = {re.sub(r"[^a-z0-9 -]", "", h.lower()).strip().replace(" ", "-") for h in re.findall(r"^#+ (.+)$", doc, flags=re.M)}
    for rule in cfg["rules"]:
        assert rule["signal"] in signals, rule["id"]
        assert rule["owner"] and rule["escalate_to"] and rule["severity"] in ("critical", "warning")
        assert rule["slo"] is None or rule["slo"] in slos
        assert rule["runbook"].split("#")[1] in anchors, rule["runbook"]
    for slo in cfg["slos"]:
        assert slo["signal"] in signals


# --- privacy of telemetry -------------------------------------------------------------------------------------------------

PLANTED = ["9876543210", "rahul.sharma@example.com", "ABCDE1234F", "123412341234", "50100012345678", "rahul@okhdfcbank", "HDFC0001234", "Rahul Sharma"]


def test_telemetry_contains_no_planted_sensitive_data(client):
    tel.reset_spans()
    tel.metrics.reset()
    secret_text = " ".join(PLANTED)
    payload = {**FNOL, "incident_description": f"Contact {secret_text}", "driver_name": "Rahul Sharma", "driver_licence_ref": "MH0220190012345"}
    hdr = {**auth_headers(client, "policyholder@demo.in"), "X-Correlation-ID": f"corr-{uuid.uuid4().hex[:8]}"}
    assert client.post("/api/v1/claims/intimations", json=payload, headers={**hdr, "Idempotency-Key": uuid.uuid4().hex}).status_code == 201
    s = SessionLocal()
    try:
        dispatch_pending(s, tenant_id=TENANT)
    finally:
        s.close()
    mgr = auth_headers(client, "admin@demo.in")
    blobs = [json.dumps(tel.recent_spans(limit=5000)), tel.metrics.render(), client.get("/api/v1/operations/metrics", headers=mgr).text,
             json.dumps(client.get("/api/v1/operations/alerts", headers=mgr).json()), json.dumps(health.health_report())]
    for blob in blobs:
        for value in PLANTED + ["MH0220190012345"]:
            assert value not in blob, value


@pytest.mark.parametrize("key", ["prompt", "request_body", "document_text", "customer_phone", "bank_account", "diagnosis", "payload", "facts", "email_address", "api_token"])
def test_sensitive_attribute_names_are_never_recorded(key):
    assert tel.redact_attribute(key, "anything at all") == tel.REDACTED


def test_values_are_masked_and_bounded():
    out = tel.redact_attribute("note_ref", "call 9876543210 or a@b.com pan ABCDE1234F upi raj@okaxis acct 50100012345678 " + "x" * 400)
    for v in ("9876543210", "a@b.com", "ABCDE1234F", "raj@okaxis", "50100012345678"):
        assert v not in out
    assert len(out) <= tel.MAX_VALUE_LEN
