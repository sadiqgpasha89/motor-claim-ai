"""Durable event bus on top of the transactional outbox.

The outbox row is written in the same transaction as the business change. A relay (dispatch_pending) then
delivers each event to each registered consumer. One `event_deliveries` row per (event, consumer) makes
delivery idempotent. A failed delivery retries with backoff. After max attempts it becomes `dead`: this is the
consumer-side dead letter queue, and an operator can replay it.

The relay (services/events/relay.py) calls dispatch_pending on a schedule. Events are claimed with a lease so several
workers never process the same event, and an event is marked `published` only after every consumer acknowledged it.
Delivery is at-least-once: a consumer must be idempotent and should use the outbox event id as its idempotency key.
shortcut: consumers run in process. Replace them with a broker (Kafka, SQS) when volume needs it; the interface stays.
"""
from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import update
from sqlalchemy.orm import Session

from packages.observability.telemetry import continue_trace, span
from services.claims.models import DeliveryAttempt, EventDelivery, OutboxEvent

Handler = Callable[[Session, OutboxEvent], None]


@dataclass(frozen=True)
class Consumer:
    name: str
    event_types: frozenset[str]  # a single "*" means every event
    handler: Handler


_CONSUMERS: dict[str, Consumer] = {}


def register_consumer(name: str, event_types: set[str] | frozenset[str], handler: Handler) -> None:
    _CONSUMERS[name] = Consumer(name=name, event_types=frozenset(event_types), handler=handler)


def consumers() -> list[Consumer]:
    return list(_CONSUMERS.values())


def _wants(consumer: Consumer, event_type: str) -> bool:
    return "*" in consumer.event_types or event_type in consumer.event_types


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


LEASE_SECONDS = 60
MAX_BACKOFF_SECONDS = 300
OPEN_STATUSES = ("pending", "retrying")


def _backoff(attempts: int) -> timedelta:
    return timedelta(seconds=min(MAX_BACKOFF_SECONDS, 2 ** attempts))


def _claim_events(db: Session, *, tenant_id: str, worker_id: str, now: datetime, limit: int) -> list[OutboxEvent]:
    """Lease up to `limit` open events (oldest first). The conditional UPDATE is the compare-and-set that makes it race-safe."""
    candidates = (
        db.query(OutboxEvent.id)
        .filter(OutboxEvent.tenant_id == tenant_id, OutboxEvent.status.in_(OPEN_STATUSES))
        .order_by(OutboxEvent.created_at.asc(), OutboxEvent.id.asc())
        .limit(limit * 3)
        .all()
    )
    claimed: list[str] = []
    for (eid,) in candidates:
        if len(claimed) >= limit:
            break
        res = db.execute(
            update(OutboxEvent)
            .where(
                OutboxEvent.id == eid,
                OutboxEvent.status.in_(OPEN_STATUSES),
                (OutboxEvent.lease_owner.is_(None)) | (OutboxEvent.lease_expires_at < now),
            )
            .values(lease_owner=worker_id, lease_expires_at=now + timedelta(seconds=LEASE_SECONDS))
        )
        if getattr(res, "rowcount", 0) == 1:
            claimed.append(eid)
    db.commit()
    if not claimed:
        return []
    rows = db.query(OutboxEvent).filter(OutboxEvent.id.in_(claimed)).order_by(OutboxEvent.created_at.asc(), OutboxEvent.id.asc()).all()
    for r in rows:
        db.refresh(r)
    return rows


def _settle_event(db: Session, evt: OutboxEvent, now: datetime) -> None:
    wanted = [c.name for c in consumers() if _wants(c, evt.event_type)]
    rows = db.query(EventDelivery).filter(EventDelivery.outbox_event_id == evt.id).all()
    by_consumer = {r.consumer: r for r in rows}
    statuses = [by_consumer[n].status if n in by_consumer else "pending" for n in wanted]
    if wanted and all(st == "delivered" for st in statuses):
        evt.status, evt.published_at, evt.last_error = "published", now, None
    elif any(st == "dead" for st in statuses):
        evt.status = "dead_letter"
        evt.last_error = next((by_consumer[n].last_error for n in wanted if n in by_consumer and by_consumer[n].status == "dead"), None)
    elif any(st == "failed" for st in statuses):
        evt.status = "retrying"
    else:
        evt.status = "pending"
    evt.lease_owner = None
    evt.lease_expires_at = None


def dispatch_pending(
    db: Session, *, tenant_id: str, now: datetime | None = None, max_attempts: int = 3, limit: int = 200, worker_id: str | None = None,
) -> dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    worker_id = worker_id or f"manual-{uuid.uuid4().hex[:8]}"
    events = _claim_events(db, tenant_id=tenant_id, worker_id=worker_id, now=now, limit=limit)
    summary = {"delivered": 0, "failed": 0, "dead": 0, "skipped": 0}
    for evt in events:  # oldest first keeps per-claim order
        for consumer in consumers():
            if not _wants(consumer, evt.event_type):
                continue
            delivery = (
                db.query(EventDelivery)
                .filter(EventDelivery.outbox_event_id == evt.id, EventDelivery.consumer == consumer.name)
                .first()
            )
            if delivery is None:
                delivery = EventDelivery(tenant_id=tenant_id, outbox_event_id=evt.id, consumer=consumer.name)
                db.add(delivery)
                db.flush()
            retry_at = _aware(delivery.next_attempt_at)
            if delivery.status in ("delivered", "dead") or (retry_at is not None and retry_at > now):
                summary["skipped"] += 1
                continue
            try:
                with continue_trace(evt.correlation_id), span("outbox.consume", consumer=consumer.name, event_type=evt.event_type, attempt=delivery.attempts + 1):
                    with db.begin_nested():  # a failing handler must not leave half-written rows
                        consumer.handler(db, evt)
            except Exception as exc:  # noqa: BLE001 - any handler failure is a delivery failure
                delivery.attempts += 1
                delivery.last_error = f"{type(exc).__name__}: {exc}"[:500]
                if delivery.attempts >= max_attempts:
                    delivery.status = "dead"
                    summary["dead"] += 1
                else:
                    delivery.status = "failed"
                    delivery.next_attempt_at = now + _backoff(delivery.attempts)
                    summary["failed"] += 1
                db.add(DeliveryAttempt(tenant_id=tenant_id, delivery_id=delivery.id, attempt_no=delivery.attempts,
                                       outcome=delivery.status if delivery.status == "dead" else "failed", error=delivery.last_error, attempted_at=now))
                continue
            delivery.attempts += 1
            delivery.status = "delivered"
            delivery.delivered_at = now
            delivery.last_error = None
            db.add(DeliveryAttempt(tenant_id=tenant_id, delivery_id=delivery.id, attempt_no=delivery.attempts, outcome="delivered", attempted_at=now))
            summary["delivered"] += 1
        db.flush()
        _settle_event(db, evt, now)
    db.commit()
    return summary


def requeue_outbox_event(db: Session, evt: OutboxEvent) -> OutboxEvent:
    """Operator control: put an event, and every undelivered delivery of it, back in the queue."""
    for d in db.query(EventDelivery).filter(EventDelivery.outbox_event_id == evt.id, EventDelivery.status != "delivered").all():
        replay_dead_delivery(db, d)
    evt.status, evt.last_error, evt.lease_owner, evt.lease_expires_at = "pending", None, None, None
    return evt


def replay_dead_delivery(db: Session, delivery: EventDelivery) -> EventDelivery:
    """Put a dead delivery back in the queue. The next dispatch retries it from attempt zero."""
    delivery.status = "pending"
    delivery.attempts = 0
    delivery.next_attempt_at = None
    delivery.last_error = None
    evt = db.get(OutboxEvent, delivery.outbox_event_id)
    if evt is not None and evt.status in ("dead_letter", "published"):
        evt.status = "pending"
        evt.lease_owner, evt.lease_expires_at = None, None
    return delivery
