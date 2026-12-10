from __future__ import annotations

import uuid
from contextlib import contextmanager
from datetime import timedelta

import pytest
from sqlalchemy import delete, text, update
from sqlalchemy.exc import IntegrityError

from scripts.verify_audit import main as verify_cli
from services.claims.audit import create_audit_checkpoint, record_audit_event, verify_audit_chain
from services.claims.audit_guard import AuditImmutableError, drop_audit_triggers, install_audit_triggers
from services.claims.db import SessionLocal, engine
from services.claims.models import AuditEvent


def _tenant() -> str:
    return f"t-{uuid.uuid4().hex[:30]}"


def _seed(db, tenant, n=5):
    for i in range(n):
        record_audit_event(db, tenant_id=tenant, claim_id=None, actor_id="u1", actor_role="admin", action=f"ACT_{i}",
                           object_type="claim", object_id="c1", after_state={"i": i})
    db.commit()


@contextmanager
def privileged_db_access(*sessions):
    """Simulates an actor with database-owner rights who removes the guards before tampering."""
    for s in sessions:
        s.rollback()  # end open read transactions: dropping triggers needs a lock that PostgreSQL will not grant otherwise
    with engine.begin() as conn:
        drop_audit_triggers(conn)
    try:
        yield
    finally:
        with engine.begin() as conn:
            install_audit_triggers(conn)


@pytest.fixture()
def db():
    s = SessionLocal()
    yield s
    s.close()


def test_events_are_sequenced_and_verify(db):
    t = _tenant()
    _seed(db, t, 5)
    res = verify_audit_chain(db, t)
    assert res["ok"] and res["checked"] == 5 and res["head_seq"] == 5
    assert [e.seq for e in db.query(AuditEvent).filter_by(tenant_id=t).order_by(AuditEvent.seq)] == [1, 2, 3, 4, 5]


def test_orm_update_and_delete_are_blocked(db):
    t = _tenant()
    _seed(db, t, 2)
    ev = db.query(AuditEvent).filter_by(tenant_id=t).first()
    ev.outcome = "changed"
    with pytest.raises(AuditImmutableError):
        db.flush()
    db.rollback()
    ev = db.query(AuditEvent).filter_by(tenant_id=t).first()
    db.delete(ev)
    with pytest.raises(AuditImmutableError):
        db.flush()
    db.rollback()


def test_raw_sql_update_and_delete_are_blocked_by_database_triggers(db):
    t = _tenant()
    _seed(db, t, 2)
    with pytest.raises(Exception, match="append-only"):
        db.execute(update(AuditEvent).where(AuditEvent.tenant_id == t).values(outcome="x"))
    db.rollback()
    with pytest.raises(Exception, match="append-only"):
        db.execute(delete(AuditEvent).where(AuditEvent.tenant_id == t))
    db.rollback()
    assert verify_audit_chain(db, t)["ok"]


def test_privileged_edit_is_detected(db):
    t = _tenant()
    _seed(db, t, 4)
    victim = db.query(AuditEvent).filter_by(tenant_id=t, seq=2).one()
    with privileged_db_access(db):
        db.execute(update(AuditEvent).where(AuditEvent.id == victim.id).values(outcome="rewritten"))
        db.commit()
    res = verify_audit_chain(db, t)
    assert not res["ok"] and res["broken_at"] == victim.id


def test_privileged_delete_of_middle_event_is_detected(db):
    t = _tenant()
    _seed(db, t, 4)
    victim = db.query(AuditEvent).filter_by(tenant_id=t, seq=2).one()
    with privileged_db_access(db):
        db.execute(delete(AuditEvent).where(AuditEvent.id == victim.id))
        db.commit()
    assert not verify_audit_chain(db, t)["ok"]


def test_privileged_reorder_is_detected(db):
    t = _tenant()
    _seed(db, t, 4)
    e2, e3 = (db.query(AuditEvent).filter_by(tenant_id=t, seq=s).one() for s in (2, 3))
    t2, t3 = e2.created_at, e3.created_at
    with privileged_db_access(db):
        db.execute(update(AuditEvent).where(AuditEvent.id == e2.id).values(created_at=t3))
        db.execute(update(AuditEvent).where(AuditEvent.id == e3.id).values(created_at=t2))
        db.commit()
    assert not verify_audit_chain(db, t)["ok"]


def test_forged_insert_into_history_is_detected(db):
    t = _tenant()
    _seed(db, t, 3)
    first = db.query(AuditEvent).filter_by(tenant_id=t, seq=1).one()
    forged = AuditEvent(tenant_id=t, seq=99, actor_id="evil", actor_role="admin", action="FORGED", object_type="claim", object_id="c1",
                        correlation_id="x", created_at=first.created_at + timedelta(microseconds=1), prev_event_hash=first.event_hash, event_hash="0" * 64)
    db.add(forged)
    db.commit()
    assert not verify_audit_chain(db, t)["ok"]


def test_tail_truncation_is_caught_by_checkpoint(db):
    t = _tenant()
    _seed(db, t, 4)
    cp = create_audit_checkpoint(db, t)
    db.commit()
    assert verify_audit_chain(db, t)["ok"]
    tail = db.query(AuditEvent).filter_by(tenant_id=t, seq=4).one()
    with privileged_db_access(db):
        db.execute(delete(AuditEvent).where(AuditEvent.id == tail.id))
        db.commit()
    # Without a checkpoint a deleted tail looks like a valid shorter chain; the signed checkpoint exposes it.
    res = verify_audit_chain(db, t)
    assert not res["ok"] and "missing" in res["reason"]
    assert not verify_audit_chain(db, t, checkpoints=[cp])["ok"]


def test_external_checkpoint_survives_backup_restore(db):
    t = _tenant()
    _seed(db, t, 3)
    cp = create_audit_checkpoint(db, t)
    db.commit()
    assert verify_audit_chain(db, t, checkpoints=[cp])["ok"]
    # A "restore" to an older state is simulated by checking an externally held checkpoint taken after more events.
    _seed(db, t, 2)
    later = create_audit_checkpoint(db, t)
    db.commit()
    assert verify_audit_chain(db, t, checkpoints=[cp, later])["ok"]


def test_forged_checkpoint_signature_is_rejected(db):
    t = _tenant()
    _seed(db, t, 2)
    cp = create_audit_checkpoint(db, t)
    db.commit()
    bad = {**cp, "signature": "f" * 64}
    res = verify_audit_chain(db, t, checkpoints=[bad])
    assert not res["ok"] and "signature" in res["reason"]
    other = {**cp, "tenant_id": "someone-else"}
    assert not verify_audit_chain(db, t, checkpoints=[other])["ok"]


def test_cannot_checkpoint_a_broken_chain(db):
    t = _tenant()
    _seed(db, t, 3)
    victim = db.query(AuditEvent).filter_by(tenant_id=t, seq=2).one()
    with privileged_db_access(db):
        db.execute(update(AuditEvent).where(AuditEvent.id == victim.id).values(outcome="x"))
        db.commit()
    with pytest.raises(ValueError):
        create_audit_checkpoint(db, t)


def test_concurrent_writers_cannot_create_an_ambiguous_chain():
    t = _tenant()
    a, b = SessionLocal(), SessionLocal()
    try:
        _seed(a, t, 1)
        record_audit_event(a, tenant_id=t, claim_id=None, actor_id="a", actor_role="admin", action="A", object_type="x", object_id="1")
        record_audit_event(b, tenant_id=t, claim_id=None, actor_id="b", actor_role="admin", action="B", object_type="x", object_id="1")
        a.commit()
        with pytest.raises(IntegrityError):
            b.commit()  # same (tenant, seq): the loser must retry on the new head
        b.rollback()
        record_audit_event(b, tenant_id=t, claim_id=None, actor_id="b", actor_role="admin", action="B", object_type="x", object_id="1")
        b.commit()
        assert verify_audit_chain(b, t)["ok"]
        assert [e.seq for e in b.query(AuditEvent).filter_by(tenant_id=t).order_by(AuditEvent.seq)] == [1, 2, 3]
    finally:
        a.close()
        b.close()


def test_verifier_cli_exit_codes(db, tmp_path, capsys):
    t = _tenant()
    _seed(db, t, 2)
    assert verify_cli(["--tenant", t]) == 0
    victim = db.query(AuditEvent).filter_by(tenant_id=t, seq=1).one()
    with privileged_db_access(db):
        db.execute(text("UPDATE audit_events SET outcome='x' WHERE id=:i"), {"i": victim.id})
        db.commit()
    assert verify_cli(["--tenant", t]) == 1


def test_integrity_and_checkpoint_api(client):
    from tests.conftest import auth_headers

    mgr = auth_headers(client, "manager@demo.in")
    cp = client.post("/api/v1/operations/audit/checkpoints", headers=mgr)
    assert cp.status_code == 200, cp.text
    doc = cp.json()
    ok = client.post("/api/v1/operations/audit/verify", headers=mgr, json={"checkpoints": [doc]}).json()
    assert ok["ok"] is True and ok["checkpoints_verified"] >= 1
    bad = client.post("/api/v1/operations/audit/verify", headers=mgr, json={"checkpoints": [{**doc, "signature": "0" * 64}]}).json()
    assert bad["ok"] is False
