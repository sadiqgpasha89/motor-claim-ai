"""Production monitoring of AI decisions: overrides and fraud-alert dispositions by cohort, drift, and rollback readiness."""
from __future__ import annotations

import math
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from sqlalchemy.orm import Session

from packages.config import get_settings
from services.claims.models import Approval, Claim, Customer, FraudAlert
from services.evaluation.release import release_status
from services.rules_engine.responsible_ai import responsible_ai_controls

# Alert dispositions. Anything else (new, assigned, investigating, ...) is still open and not counted.
FALSE_POSITIVE_STATUSES = {"dismissed", "false_positive", "cleared", "closed_no_action"}
TRUE_POSITIVE_STATUSES = {"confirmed", "confirmed_fraud", "escalated_siu", "referred_to_siu"}
MIN_COHORT_DECISIONS = 5
COHORT_ALERT_MARGIN_PCT = 20.0  # a cohort is flagged when its rate is this many points above the overall rate
DRIFT_ALERT = 0.2  # PSI above this is a material shift (0.1-0.25 is the usual "investigate" band)
NOTE = "Computed live from alert dispositions, approvals and risk assessments. DEMO / SYNTHETIC data: small samples are flagged, not judged."


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _pct(n: int, d: int) -> float:
    return round(100.0 * n / d, 1) if d else 0.0


def cohort_of(claim: Optional[Claim], customer: Optional[Customer]) -> dict[str, str]:
    if claim is None:
        return {"language": "unknown", "vehicle_energy": "unknown", "severity": "unknown", "claim_type": "unknown"}
    return {
        "language": (customer.preferred_language if customer else None) or claim.preferred_language or "en-IN",
        "vehicle_energy": "ev" if claim.ev_battery_impacted else "non_ev",
        "severity": claim.severity_band or "unknown",
        "claim_type": claim.claim_type or "unknown",
    }


def population_stability_index(expected: Counter[str], actual: Counter[str]) -> float:
    """PSI between two category distributions. 0 = identical; > 0.2 is a material shift."""
    cats = set(expected) | set(actual)
    te, ta = sum(expected.values()), sum(actual.values())
    if not te or not ta:
        return 0.0
    psi = 0.0
    for c in cats:
        e = max(expected[c] / te, 1e-4)
        a = max(actual[c] / ta, 1e-4)
        psi += (a - e) * math.log(a / e)
    return round(psi, 4)


def _rates_by_cohort(rows: list[tuple[dict[str, str], bool]], overall_rate: float, label: str) -> tuple[dict[str, Any], list[str]]:
    table: dict[str, Any] = {}
    alerts: list[str] = []
    for dim in ("language", "vehicle_energy", "severity", "claim_type"):
        groups: dict[str, list[int]] = defaultdict(lambda: [0, 0])
        for cohorts, flag in rows:
            groups[cohorts[dim]][0] += 1
            groups[cohorts[dim]][1] += int(flag)
        table[dim] = {}
        for name, (n, hits) in sorted(groups.items()):
            rate = _pct(hits, n)
            judged = n >= MIN_COHORT_DECISIONS
            table[dim][name] = {"decisions": n, "count": hits, "rate_pct": rate, "judged": judged}
            if judged and rate > overall_rate + COHORT_ALERT_MARGIN_PCT:
                alerts.append(f"{label}: {dim}={name} is {rate}% against {overall_rate}% overall ({n} decisions). Investigate this cohort.")
    return table, alerts


def fraud_disposition_report(db: Session, tenant_id: str) -> dict[str, Any]:
    alerts = db.query(FraudAlert).filter(FraudAlert.tenant_id == tenant_id).all()
    claims = {c.id: c for c in db.query(Claim).filter(Claim.tenant_id == tenant_id).all()}
    customers = {c.id: c for c in db.query(Customer).filter(Customer.tenant_id == tenant_id).all()}
    decided = [a for a in alerts if a.status in FALSE_POSITIVE_STATUSES | TRUE_POSITIVE_STATUSES]
    fp = [a for a in decided if a.status in FALSE_POSITIVE_STATUSES]
    overall = _pct(len(fp), len(decided))
    rows = []
    for a in decided:
        claim = claims.get(a.claim_id or "")
        rows.append((cohort_of(claim, customers.get(claim.customer_id or "") if claim else None), a.status in FALSE_POSITIVE_STATUSES))
    table, flags = _rates_by_cohort(rows, overall, "fraud false-positive rate")
    return {"alerts_total": len(alerts), "alerts_decided": len(decided), "false_positives": len(fp), "false_positive_rate_pct": overall, "by_cohort": table, "alerts": flags,
            "policy": "A fraud score only raises an alert for an investigator; it cannot reject a claim or hold a payment without an authorised human decision."}


def override_report(db: Session, tenant_id: str) -> dict[str, Any]:
    approvals = [a for a in db.query(Approval).filter(Approval.tenant_id == tenant_id).all() if a.decision != "pending"]
    claims = {c.id: c for c in db.query(Claim).filter(Claim.tenant_id == tenant_id).all()}
    customers = {c.id: c for c in db.query(Customer).filter(Customer.tenant_id == tenant_id).all()}
    overridden = [a for a in approvals if a.decision != "approved"]
    overall = _pct(len(overridden), len(approvals))
    rows = []
    for a in approvals:
        claim = claims.get(a.claim_id or "")
        rows.append((cohort_of(claim, customers.get(claim.customer_id or "") if claim else None), a.decision != "approved"))
    table, flags = _rates_by_cohort(rows, overall, "human override rate")
    cfg = responsible_ai_controls(db)["human_override"]
    if len(approvals) >= cfg["min_decisions_for_alert"] and overall > cfg["override_rate_alert_pct"]:
        flags.append(f"human override rate {overall}% is above {cfg['override_rate_alert_pct']}%. Review the agents.")
    return {"decisions": len(approvals), "overridden": len(overridden), "override_rate_pct": overall, "by_cohort": table, "alerts": flags}


def drift_report(db: Session, tenant_id: str, *, now: Optional[datetime] = None, window_days: int = 30) -> dict[str, Any]:
    """Compares the risk-tier and fraud-confidence mix of the last window with the window before it."""
    now = _aware(now or datetime.now(timezone.utc))
    cut = now - timedelta(days=window_days)
    older_cut = cut - timedelta(days=window_days)
    claims = db.query(Claim).filter(Claim.tenant_id == tenant_id).all()
    recent = Counter(c.risk_tier for c in claims if _aware(c.created_at) >= cut)
    before = Counter(c.risk_tier for c in claims if older_cut <= _aware(c.created_at) < cut)
    enough = sum(recent.values()) >= 20 and sum(before.values()) >= 20
    psi = population_stability_index(before, recent) if enough else None
    conf_recent = [float(a.confidence) for a in db.query(FraudAlert).filter(FraudAlert.tenant_id == tenant_id).all() if _aware(a.created_at) >= cut]
    return {
        "window_days": window_days, "risk_tier_psi": psi, "recent_claims": sum(recent.values()), "previous_claims": sum(before.values()),
        "recent_risk_tiers": dict(recent), "previous_risk_tiers": dict(before),
        "mean_fraud_confidence_recent": round(sum(conf_recent) / len(conf_recent), 3) if conf_recent else None,
        "status": "insufficient_data" if not enough else ("drift" if psi is not None and psi > DRIFT_ALERT else "stable"),
        "alerts": [f"risk-tier mix shifted (PSI {psi}); check for a model, prompt or population change"] if psi is not None and psi > DRIFT_ALERT else [],
    }


def model_monitor_report(db: Session, tenant_id: str) -> dict[str, Any]:
    settings = get_settings()
    release = release_status(settings.ai_provider_mode)
    fraud, overrides, drift = fraud_disposition_report(db, tenant_id), override_report(db, tenant_id), drift_report(db, tenant_id)
    alerts = fraud["alerts"] + overrides["alerts"] + drift["alerts"]
    if settings.ai_provider_mode != "stub" and not release["approved"]:
        alerts.append("The configured model has no valid signed release approval; agents route to humans.")
    if settings.ai_provider_mode != "stub" and release["approved"] and not release["evaluation_current"]:
        alerts.append("Datasets, rules or thresholds changed since this release was approved; re-evaluate and re-approve.")
    return {"release": release, "fraud_dispositions": fraud, "human_overrides": overrides, "drift": drift, "alerts": alerts, "note": NOTE}
