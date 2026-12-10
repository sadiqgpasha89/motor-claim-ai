"""Background relay: delivers outbox events and sweeps SLA timers without an operator.

`run_cycle` is one pass over every tenant with open work. `run_forever` repeats it; start it inside the API
(BACKGROUND_JOBS_ENABLED=true) or as a separate process with `python -m services.events.worker`.
Every tenant is processed in its own session and transaction, so one tenant's failure never blocks or leaks into another.
"""
from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session

import services.events.consumers  # noqa: F401  (registers the built-in consumers)
from services.claims.models import EventDelivery, OutboxEvent, SLATimer
from services.events.bus import OPEN_STATUSES, dispatch_pending
from services.workflow.sla_engine import sweep_sla_breaches

_LOG = logging.getLogger(__name__)

OUTBOX_AGE_ALERT_SECONDS = 300


def _tenants_with_work(db: Session) -> list[str]:
    outbox = {t for (t,) in db.query(OutboxEvent.tenant_id).filter(OutboxEvent.status.in_(OPEN_STATUSES)).distinct()}
    sla = {t for (t,) in db.query(SLATimer.tenant_id).filter(SLATimer.completed_at.is_(None)).distinct()}
    return sorted(outbox | sla)


def run_cycle(session_factory: Callable[[], Session], *, worker_id: str | None = None, now: datetime | None = None) -> dict[str, Any]:
    worker_id = worker_id or f"relay-{uuid.uuid4().hex[:8]}"
    now = now or datetime.now(timezone.utc)
    with session_factory() as probe:
        tenants = _tenants_with_work(probe)
    result: dict[str, Any] = {"tenants": len(tenants), "delivered": 0, "failed": 0, "dead": 0, "sla_breached": 0, "errors": []}
    for tenant in tenants:
        db = session_factory()
        try:
            sweep = sweep_sla_breaches(db, tenant_id=tenant)  # emits SLABreached events + escalation tasks
            db.commit()
            result["sla_breached"] += sweep["breached_count"]
            summary = dispatch_pending(db, tenant_id=tenant, now=now, worker_id=worker_id)
            for key in ("delivered", "failed", "dead"):
                result[key] += summary[key]
        except Exception as exc:  # noqa: BLE001 - isolate tenants; surface the failure in metrics and logs
            db.rollback()
            _LOG.exception("RELAY_TENANT_FAILED tenant=%s", tenant)
            result["errors"].append({"tenant_id": tenant, "error": f"{type(exc).__name__}: {exc}"[:300]})
        finally:
            db.close()
    return result


async def run_forever(session_factory: Callable[[], Session], *, interval_seconds: float = 5.0, stop: asyncio.Event | None = None) -> None:
    worker_id = f"relay-{uuid.uuid4().hex[:8]}"
    stop = stop or asyncio.Event()
    while not stop.is_set():
        try:
            await asyncio.to_thread(run_cycle, session_factory, worker_id=worker_id)
        except Exception:  # noqa: BLE001 - the loop must survive a bad cycle
            _LOG.exception("RELAY_CYCLE_FAILED")
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval_seconds)
        except asyncio.TimeoutError:
            pass


def outbox_health(db: Session, *, tenant_id: str, now: datetime | None = None) -> dict[str, Any]:
    """Operational metrics and alert flags for the outbox and SLA escalation path."""
    now = now or datetime.now(timezone.utc)
    counts = dict(db.query(OutboxEvent.status, func.count()).filter(OutboxEvent.tenant_id == tenant_id).group_by(OutboxEvent.status).all())
    oldest = (
        db.query(func.min(OutboxEvent.created_at))
        .filter(OutboxEvent.tenant_id == tenant_id, OutboxEvent.status.in_(OPEN_STATUSES))
        .scalar()
    )
    if oldest is not None and oldest.tzinfo is None:
        oldest = oldest.replace(tzinfo=timezone.utc)
    age = max(0.0, (now - oldest).total_seconds()) if oldest else 0.0
    dead_deliveries = db.query(func.count()).select_from(EventDelivery).filter(EventDelivery.tenant_id == tenant_id, EventDelivery.status == "dead").scalar() or 0
    failed_deliveries = db.query(func.count()).select_from(EventDelivery).filter(EventDelivery.tenant_id == tenant_id, EventDelivery.status == "failed").scalar() or 0
    failed_escalations = (
        db.query(func.count())
        .select_from(EventDelivery)
        .join(OutboxEvent, OutboxEvent.id == EventDelivery.outbox_event_id)
        .filter(EventDelivery.tenant_id == tenant_id, EventDelivery.status == "dead", OutboxEvent.event_type == "SLABreached")
        .scalar()
        or 0
    )
    sla_breached = db.query(func.count()).select_from(SLATimer).filter(SLATimer.tenant_id == tenant_id, SLATimer.completed_at.is_(None), SLATimer.status == "breached").scalar() or 0
    alerts: list[str] = []
    if age > OUTBOX_AGE_ALERT_SECONDS:
        alerts.append(f"OUTBOX_BACKLOG: oldest open event is {int(age)}s old")
    if dead_deliveries:
        alerts.append(f"DELIVERY_DEAD_LETTER: {dead_deliveries} dead deliveries need replay")
    if failed_escalations:
        alerts.append(f"ESCALATION_FAILED: {failed_escalations} SLA escalation notifications are dead")
    if sla_breached:
        alerts.append(f"SLA_BREACHED: {sla_breached} open timers are breached")
    return {
        "outbox_by_status": counts,
        "oldest_open_event_age_seconds": round(age, 1),
        "deliveries_failed": failed_deliveries,
        "deliveries_dead": dead_deliveries,
        "failed_escalations": failed_escalations,
        "sla_breached_open": sla_breached,
        "alerts": alerts,
        "healthy": not alerts,
    }
