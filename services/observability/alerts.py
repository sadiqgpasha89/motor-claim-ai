"""Alert evaluation over measured signals. Tenant-scoped, role-aware, and every value carries its source and freshness."""
from __future__ import annotations

import json
import operator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from packages.observability.telemetry import metrics, percentile
from packages.security.auth import Role
from services.claims.models import (
    AgentExecutionRecord,
    Claim,
    ClaimTask,
    DeadLetterRecord,
    FraudAlert,
    OutboxEvent,
    Payment,
    SLATimer,
)
from services.events.bus import OPEN_STATUSES as OUTBOX_OPEN
from services.integrations.health import health_report
from services.observability.operations import (
    OPEN_FRAUD_STATUSES,
    PAYMENT_RECON_FAILURE_STATUSES,
    STUCK_AFTER_HOURS,
    TERMINAL_STATUSES,
)

RULES_PATH = Path(__file__).resolve().parents[2] / "governance" / "alert_rules.json"
_OPS = {">": operator.gt, ">=": operator.ge, "<": operator.lt, "<=": operator.le}
OPS_VIEWERS = {Role.CLAIMS_MANAGER, Role.AUDITOR, Role.ADMIN}
SIU_VIEWERS = {Role.SIU_INVESTIGATOR, Role.AUDITOR, Role.ADMIN}
PAYMENT_PENDING_STATUSES = {"initiated", "pending", "timeout_reconcile_pending"}
AGENT_FAILURE_STATUSES = {"failed", "timed_out", "error"}


def load_rules() -> dict[str, Any]:
    return json.loads(RULES_PATH.read_text(encoding="utf-8"))  # type: ignore[no-any-return]


def _aware(dt: Optional[datetime]) -> Optional[datetime]:
    return None if dt is None else (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc))


def _age(now: datetime, dt: Optional[datetime]) -> Optional[float]:
    d = _aware(dt)
    return max(0.0, (now - d).total_seconds()) if d else None


def _sig(value: Any, unit: str, source: str, now: datetime, *, mock: bool = False, samples: Optional[int] = None) -> dict[str, Any]:
    return {"value": value, "unit": unit, "source": source, "as_of": now.isoformat(), "is_mock_data": mock, "samples": samples}


def collect_signals(db: Session, tenant_id: str, *, now: Optional[datetime] = None) -> dict[str, dict[str, Any]]:
    now = now or datetime.now(timezone.utc)
    sig: dict[str, dict[str, Any]] = {}
    synthetic = True  # the whole dataset is DEMO / SYNTHETIC; adapter mocks are labelled separately

    cutoff = now - timedelta(hours=STUCK_AFTER_HOURS)
    claims = db.query(Claim).filter(Claim.tenant_id == tenant_id, ~Claim.status.in_(TERMINAL_STATUSES)).all()
    sig["stalled_claims"] = _sig(sum(1 for c in claims if (_aware(c.updated_at) or now) < cutoff), "claims", "claims.updated_at", now, mock=synthetic, samples=len(claims))

    sig["sla_breached_open"] = _sig(
        db.query(func.count()).select_from(SLATimer).filter(SLATimer.tenant_id == tenant_id, SLATimer.completed_at.is_(None), SLATimer.status == "breached").scalar() or 0,
        "timers", "sla_timers.status", now, mock=synthetic)

    oldest_task = db.query(func.min(ClaimTask.created_at)).filter(ClaimTask.tenant_id == tenant_id, ClaimTask.status == "open").scalar()
    open_tasks = db.query(func.count()).select_from(ClaimTask).filter(ClaimTask.tenant_id == tenant_id, ClaimTask.status == "open").scalar() or 0
    age = _age(now, oldest_task)
    sig["queue_depth_open_tasks"] = _sig(open_tasks, "tasks", "claim_tasks.status", now, mock=synthetic)
    sig["queue_oldest_open_task_hours"] = _sig(round(age / 3600, 2) if age is not None else 0.0, "hours", "claim_tasks.created_at", now, mock=synthetic, samples=open_tasks)

    oldest_event = db.query(func.min(OutboxEvent.created_at)).filter(OutboxEvent.tenant_id == tenant_id, OutboxEvent.status.in_(OUTBOX_OPEN)).scalar()
    age = _age(now, oldest_event)
    sig["outbox_oldest_age_seconds"] = _sig(round(age, 1) if age is not None else 0.0, "seconds", "outbox_events.created_at", now, mock=synthetic)
    sig["dlq_open"] = _sig(db.query(func.count()).select_from(DeadLetterRecord).filter(DeadLetterRecord.tenant_id == tenant_id, DeadLetterRecord.status == "open").scalar() or 0,
                           "records", "dead_letter_records.status", now, mock=synthetic)

    pays = db.query(Payment).filter(Payment.tenant_id == tenant_id).all()
    pending = [p for p in pays if p.status in PAYMENT_PENDING_STATUSES]
    ages = [_age(now, p.created_at) or 0.0 for p in pending]
    sig["payment_oldest_pending_minutes"] = _sig(round(max(ages) / 60, 1) if ages else 0.0, "minutes", "payments.created_at", now, mock=synthetic, samples=len(pending))
    unrec = [p for p in pays if p.status in PAYMENT_RECON_FAILURE_STATUSES and (_age(now, p.created_at) or 0.0) > 24 * 3600]
    sig["payment_unreconciled_over_24h"] = _sig(len(unrec), "payments", "payments.status", now, mock=synthetic)

    since = now - timedelta(hours=1)
    runs = [r for r in db.query(AgentExecutionRecord).filter(AgentExecutionRecord.tenant_id == tenant_id).all() if (_aware(r.created_at) or now) >= since]
    failed = sum(1 for r in runs if r.status in AGENT_FAILURE_STATUSES)
    sig["agent_failure_rate_pct"] = _sig(round(100.0 * failed / len(runs), 1) if runs else 0.0, "percent", "agent_execution_records.status (last hour)", now, mock=synthetic, samples=len(runs))

    adapters = health_report()
    down = [a for a in adapters if a["status"] in ("down", "degraded_manual_fallback")]
    sig["adapters_down"] = _sig(len(down), "adapters", "services/integrations/health.py", now, mock=any(a["is_mock"] for a in adapters), samples=len(adapters))
    sig["adapters_down"]["detail"] = [a["code"] for a in down]

    # Process-wide request metrics (this API instance since start); not tenant data, so only rates are exposed.
    ok = sum(v for (n, lab), v in metrics._counters.items() if n == "motorclaim_http_requests_total" and dict(lab).get("status_class") != "5xx")  # noqa: SLF001
    err = sum(v for (n, lab), v in metrics._counters.items() if n == "motorclaim_http_requests_total" and dict(lab).get("status_class") == "5xx")  # noqa: SLF001
    total = ok + err
    sig["api_error_rate_pct"] = _sig(round(100.0 * err / total, 2) if total else 0.0, "percent", "http middleware (this instance since start)", now, samples=int(total))
    lat = [v for (n, _), vals in metrics._hist.items() if n == "motorclaim_http_request_duration_seconds" for v in vals]  # noqa: SLF001
    p95 = percentile(lat, 95)
    sig["api_p95_seconds"] = _sig(round(p95, 3) if p95 is not None else None, "seconds", "http middleware (this instance since start)", now, samples=len(lat))

    siu_cut = now - timedelta(hours=72)
    waiting = db.query(FraudAlert).filter(FraudAlert.tenant_id == tenant_id, FraudAlert.status.in_(OPEN_FRAUD_STATUSES)).all()
    sig["siu_alerts_waiting_over_72h"] = _sig(sum(1 for a in waiting if (_aware(a.created_at) or now) < siu_cut), "alerts", "fraud_alerts.created_at", now, mock=synthetic)
    return sig


SIU_SIGNALS = {"siu_alerts_waiting_over_72h"}


def can_see(role: Role, audience: str) -> bool:
    return role in (SIU_VIEWERS if audience == "siu" else OPS_VIEWERS)


def evaluate_alerts(db: Session, tenant_id: str, role: Role, *, now: Optional[datetime] = None) -> dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    cfg = load_rules()
    signals = collect_signals(db, tenant_id, now=now)
    firing: list[dict[str, Any]] = []
    rules_seen = 0
    for rule in cfg["rules"]:
        if not can_see(role, rule["audience"]):
            continue
        rules_seen += 1
        s = signals.get(rule["signal"])
        if s is None or s["value"] is None:
            continue
        if rule.get("min_samples") and (s["samples"] or 0) < rule["min_samples"]:
            continue
        if _OPS[rule["op"]](s["value"], rule["threshold"]):
            firing.append({"id": rule["id"], "title": rule["title"], "severity": rule["severity"], "value": s["value"], "unit": s["unit"], "threshold": rule["threshold"], "op": rule["op"],
                           "owner": rule["owner"], "escalate_to": rule["escalate_to"], "slo": rule["slo"], "runbook": rule["runbook"], "source": s["source"], "as_of": s["as_of"],
                           "is_mock_data": s["is_mock_data"], "detail": s.get("detail")})
    visible_signals = {k: v for k, v in signals.items() if k not in SIU_SIGNALS or role in SIU_VIEWERS}
    firing.sort(key=lambda a: (0 if a["severity"] == "critical" else 1, a["id"]))
    return {"evaluated_at": now.isoformat(), "rules_evaluated": rules_seen, "firing": firing, "signals": visible_signals,
            "slos": [s for s in cfg["slos"] if s["signal"] in visible_signals], "note": "Values marked is_mock_data come from the DEMO / SYNTHETIC dataset or mock adapters."}
