"""Outbox relay and scheduled SLA sweeps (issue 17): pending-until-acknowledged, leases, retries, DLQ, replay, SLA automation."""
from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import pytest

import services.events.bus as bus
from services.claims.audit import emit_outbox_event
from services.claims.db import SessionLocal
from services.claims.models import Claim, ClaimTask, DeliveryAttempt, EventDelivery, OutboxEvent, SLATimer
from services.events.bus import dispatch_pending, replay_dead_delivery, requeue_outbox_event
from services.events.relay import outbox_health, run_cycle, run_forever
from services.integrations.resilience import reset_breakers
from services.integrations.sandbox import reset_faults
from services.workflow.sla_engine import pause_active_sla_timers, resume_paused_sla_timers, sweep_sla_breaches
from tests.conftest import auth_headers


@pytest.fixture(autouse=True)
def _clean():
    reset_faults()
    reset_breakers()
    yield
    reset_faults()
    reset_breakers()


@pytest.fixture()
def db():
    s = SessionLocal()
    yield s
    s.close()


@pytest.fixture()
def tenant(db):
    """An isolated tenant so these tests do not touch other tests' events."""
    return f"t-{uuid.uuid4().hex[:30]}"


@pytest.fixture()
def custom_consumer():
    """Register a throwaway consumer for one event type and always clean it up."""
    registered: list[str] = []

    def add(name, event_type, handler):
        bus.register_consumer(name, {event_type}, handler)
        registered.append(name)

    yield add
    for n in registered:
        bus._CONSUMERS.pop(n, None)


@pytest.fixture(autouse=True)
def _only_custom_consumers():
    """Park the built-in consumers so events of made-up types are only seen by the test's own consumer."""
    saved = dict(bus._CONSUMERS)
    for name in list(bus._CONSUMERS):
        bus._CONSUMERS[name] = bus.Consumer(name, frozenset({"__none__"}), saved[name].handler)
    yield
    bus._CONSUMERS.clear()
    bus._CONSUMERS.update(saved)


def _emit(db, tenant, etype="TestEvent", key=None):
    evt = emit_outbox_event(db, tenant_id=tenant, aggregate_id="agg-1", event_type=etype, payload={}, idempotency_key=key or f"{etype}:{uuid.uuid4()}")
    return evt


def test_committed_transaction_yields_pending_event_and_rollback_yields_none(db, tenant):
    kept = _emit(db, tenant, key=f"k:{uuid.uuid4()}")
    db.commit()
    assert db.get(OutboxEvent, kept.id).status == "pending"
    dropped = _emit(db, tenant, key=f"drop:{uuid.uuid4()}")
    db.flush()
    dropped_key = dropped.idempotency_key
    db.rollback()
    assert db.query(OutboxEvent).filter_by(idempotency_key=dropped_key).count() == 0


def test_event_is_published_only_after_every_consumer_acknowledges(db, tenant, custom_consumer):
    seen = []
    custom_consumer("ok", "TestEvent", lambda _db, e: seen.append(e.id))
    evt = _emit(db, tenant)
    db.commit()
    assert db.get(OutboxEvent, evt.id).status == "pending" and db.get(OutboxEvent, evt.id).published_at is None
    dispatch_pending(db, tenant_id=tenant)
    db.refresh(evt)
    assert evt.status == "published" and evt.published_at is not None and seen == [evt.id]


def test_events_are_dispatched_automatically_after_restart(tenant, custom_consumer):
    seen = []
    custom_consumer("ok", "TestEvent", lambda _db, e: seen.append(e.id))
    a = SessionLocal()
    evt = _emit(a, tenant)
    a.commit()
    a.close()  # "process dies" before anything is delivered
    result = run_cycle(SessionLocal)  # a freshly started relay picks the event up with no operator action
    assert result["delivered"] >= 1 and evt.id in seen


def test_publisher_outage_retries_with_backoff_then_dead_letters_and_replays(db, tenant, custom_consumer):
    state = {"down": True, "calls": 0}

    def flaky(_db, _e):
        state["calls"] += 1
        if state["down"]:
            raise ConnectionError("broker unavailable")

    custom_consumer("flaky", "TestEvent", flaky)
    evt = _emit(db, tenant)
    db.commit()
    t0 = datetime.now(timezone.utc)
    s1 = dispatch_pending(db, tenant_id=tenant, now=t0)
    assert s1["failed"] == 1 and db.get(OutboxEvent, evt.id).status == "retrying"
    assert dispatch_pending(db, tenant_id=tenant, now=t0 + timedelta(milliseconds=500))["failed"] == 0  # still backing off
    s2 = dispatch_pending(db, tenant_id=tenant, now=t0 + timedelta(minutes=1))
    s3 = dispatch_pending(db, tenant_id=tenant, now=t0 + timedelta(minutes=10))
    assert s2["failed"] == 1 and s3["dead"] == 1
    db.refresh(evt)
    assert evt.status == "dead_letter" and "broker unavailable" in (evt.last_error or "")
    delivery = db.query(EventDelivery).filter_by(outbox_event_id=evt.id).one()
    history = db.query(DeliveryAttempt).filter_by(delivery_id=delivery.id).order_by(DeliveryAttempt.attempt_no).all()
    assert [h.outcome for h in history] == ["failed", "failed", "dead"]
    # No more attempts for a dead delivery until an operator replays it.
    assert dispatch_pending(db, tenant_id=tenant, now=t0 + timedelta(hours=1))["failed"] == 0
    state["down"] = False
    replay_dead_delivery(db, delivery)
    db.commit()
    assert dispatch_pending(db, tenant_id=tenant, now=t0 + timedelta(hours=2))["delivered"] == 1
    db.refresh(evt)
    assert evt.status == "published"


def test_poison_message_does_not_block_other_events(db, tenant, custom_consumer):
    delivered = []

    def picky(_db, e):
        if e.payload.get("poison"):
            raise ValueError("cannot parse")
        delivered.append(e.id)

    custom_consumer("picky", "TestEvent", picky)
    poison = emit_outbox_event(db, tenant_id=tenant, aggregate_id="a", event_type="TestEvent", payload={"poison": True}, idempotency_key=f"p:{uuid.uuid4()}")
    good = _emit(db, tenant)
    db.commit()
    t0 = datetime.now(timezone.utc)
    for minutes in (0, 5, 30):
        dispatch_pending(db, tenant_id=tenant, now=t0 + timedelta(minutes=minutes))
    db.refresh(poison), db.refresh(good)
    assert poison.status == "dead_letter" and good.status == "published" and delivered == [good.id]


def test_duplicate_delivery_does_not_repeat_the_business_action(db, tenant, custom_consumer):
    actions = []
    custom_consumer("pay", "TestEvent", lambda _db, e: actions.append(e.id))
    evt = _emit(db, tenant)
    db.commit()
    dispatch_pending(db, tenant_id=tenant)
    # Operator retry of an already-published event and a second relay pass must not run the consumer again.
    requeue_outbox_event(db, db.get(OutboxEvent, evt.id))
    db.commit()
    dispatch_pending(db, tenant_id=tenant)
    dispatch_pending(db, tenant_id=tenant)
    assert actions == [evt.id]


def test_emit_with_same_idempotency_key_returns_the_same_event(db, tenant):
    a = _emit(db, tenant, key="same-key-" + tenant)
    db.commit()
    b = emit_outbox_event(db, tenant_id=tenant, aggregate_id="agg-1", event_type="TestEvent", payload={}, idempotency_key="same-key-" + tenant)
    assert a.id == b.id


def test_leases_stop_two_workers_processing_the_same_event(tenant, custom_consumer):
    handled = []
    custom_consumer("slow", "TestEvent", lambda _db, e: handled.append(e.id))
    a, b = SessionLocal(), SessionLocal()
    try:
        evt = _emit(a, tenant)
        a.commit()
        now = datetime.now(timezone.utc)
        first = bus._claim_events(a, tenant_id=tenant, worker_id="w1", now=now, limit=10)
        second = bus._claim_events(b, tenant_id=tenant, worker_id="w2", now=now, limit=10)
        assert [e.id for e in first] == [evt.id] and second == []
        # A crashed worker's lease expires and another worker takes over.
        later = now + timedelta(seconds=bus.LEASE_SECONDS + 1)
        third = bus._claim_events(b, tenant_id=tenant, worker_id="w2", now=later, limit=10)
        assert [e.id for e in third] == [evt.id]
    finally:
        a.close()
        b.close()


def test_background_loop_delivers_without_operator(tenant, custom_consumer):
    seen = []
    custom_consumer("ok", "TestEvent", lambda _db, e: seen.append(e.id))
    s = SessionLocal()
    evt = _emit(s, tenant)
    s.commit()
    s.close()

    async def go():
        stop = asyncio.Event()
        task = asyncio.create_task(run_forever(SessionLocal, interval_seconds=0.05, stop=stop))
        for _ in range(100):
            if evt.id in seen:
                break
            await asyncio.sleep(0.05)
        stop.set()
        await task

    asyncio.run(go())
    assert evt.id in seen


# --- SLA automation ------------------------------------------------------------------------------------------------

def _timer(db, tenant, claim_id, *, due_in_hours, stage="assessment"):
    t = SLATimer(tenant_id=tenant, claim_id=claim_id, stage=stage, start_event="start", stop_event="stop",
                 started_at=datetime.now(timezone.utc) - timedelta(hours=48), due_at=datetime.now(timezone.utc) + timedelta(hours=due_in_hours))
    db.add(t)
    db.commit()
    return t


def _any_claim_id(db) -> str:
    return db.query(Claim.id).first()[0]


def test_sla_breach_is_detected_and_escalated_without_calling_the_endpoint(db, custom_consumer):
    tenant = f"t-{uuid.uuid4().hex[:30]}"
    cid = _any_claim_id(db)
    timer = _timer(db, tenant, cid, due_in_hours=-3)
    custom_consumer("escalations", "SLABreached", lambda _db, e: None)
    result = run_cycle(SessionLocal)
    assert result["sla_breached"] >= 1
    db.expire_all()
    assert db.query(ClaimTask).filter_by(tenant_id=tenant, task_type="sla_breach_escalation").count() == 1
    evt = db.query(OutboxEvent).filter_by(tenant_id=tenant, event_type="SLABreached").one()
    assert evt.idempotency_key == f"SLABreached:{timer.id}" and evt.status == "published"
    # Running again does not duplicate the escalation or the event.
    run_cycle(SessionLocal)
    assert db.query(ClaimTask).filter_by(tenant_id=tenant, task_type="sla_breach_escalation").count() == 1
    assert db.query(OutboxEvent).filter_by(tenant_id=tenant, event_type="SLABreached").count() == 1


def test_sla_sweep_is_tenant_isolated(db):
    cid = _any_claim_id(db)
    ta, tb = f"t-{uuid.uuid4().hex[:30]}", f"t-{uuid.uuid4().hex[:30]}"
    _timer(db, ta, cid, due_in_hours=-2, stage="a")
    other = _timer(db, tb, cid, due_in_hours=-2, stage="b")
    res = sweep_sla_breaches(db, tenant_id=ta)
    db.commit()
    assert res["breached_count"] == 1 and other.id not in res["breached_timer_ids"]
    assert db.query(OutboxEvent).filter_by(tenant_id=tb).count() == 0


def test_sla_pause_stops_the_clock_and_resume_extends_the_deadline(db):
    tenant = f"t-{uuid.uuid4().hex[:30]}"
    claim = db.query(Claim).first()
    t = _timer(db, tenant, claim.id, due_in_hours=1, stage="paused-stage")
    # Pause an hour ago, due_at now in the past: a paused timer must not breach.
    pause_active_sla_timers(db, claim_id=claim.id, reason="awaiting documents")
    t.paused_at = datetime.now(timezone.utc) - timedelta(hours=3)
    t.due_at = datetime.now(timezone.utc) - timedelta(hours=1)
    db.commit()
    assert sweep_sla_breaches(db, tenant_id=tenant)["breached_count"] == 0
    resume_paused_sla_timers(db, claim_id=claim.id)
    db.commit()
    db.refresh(t)
    # Paused for ~3h: the deadline moves out by ~3h so it is ~2h in the future, not breached.
    due = t.due_at if t.due_at.tzinfo else t.due_at.replace(tzinfo=timezone.utc)
    assert due > datetime.now(timezone.utc) + timedelta(hours=1, minutes=30)
    assert t.paused is False and t.paused_at is None and t.status != "breached"


def test_timezone_aware_deadlines(db):
    tenant = f"t-{uuid.uuid4().hex[:30]}"
    cid = _any_claim_id(db)
    ist = timezone(timedelta(hours=5, minutes=30))
    soon = datetime.now(ist) + timedelta(hours=1)
    t = SLATimer(tenant_id=tenant, claim_id=cid, stage="tz", start_event="s", stop_event="e", due_at=soon)
    db.add(t)
    db.commit()
    assert sweep_sla_breaches(db, tenant_id=tenant)["breached_count"] == 0
    t.due_at = datetime.now(ist) - timedelta(minutes=5)
    db.commit()
    assert sweep_sla_breaches(db, tenant_id=tenant)["breached_count"] == 1


# --- observability --------------------------------------------------------------------------------------------------

def test_outbox_health_reports_backlog_and_dead_letters(db, tenant, custom_consumer):
    custom_consumer("bad", "TestEvent", lambda _db, e: (_ for _ in ()).throw(RuntimeError("down")))
    evt = _emit(db, tenant)
    db.commit()
    created = db.get(OutboxEvent, evt.id).created_at
    created = created if created.tzinfo else created.replace(tzinfo=timezone.utc)
    health = outbox_health(db, tenant_id=tenant, now=created + timedelta(minutes=10))
    assert not health["healthy"] and any(a.startswith("OUTBOX_BACKLOG") for a in health["alerts"])
    t0 = datetime.now(timezone.utc)
    for minutes in (0, 5, 30):
        dispatch_pending(db, tenant_id=tenant, now=t0 + timedelta(minutes=minutes))
    health = outbox_health(db, tenant_id=tenant)
    assert health["deliveries_dead"] == 1 and any(a.startswith("DELIVERY_DEAD_LETTER") for a in health["alerts"])


def test_outbox_health_endpoint(client):
    r = client.get("/api/v1/operations/outbox/health", headers=auth_headers(client, "manager@demo.in"))
    assert r.status_code == 200 and {"alerts", "healthy", "outbox_by_status"} <= set(r.json())
