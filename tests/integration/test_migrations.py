"""Migration validation (issue 24): fresh upgrade, upgrade from an older revision with data, drift, rollback, startup guards.

Runs against a throwaway SQLite file by default. Set MIGRATION_TEST_DATABASE_URL to a PostgreSQL URL (CI does) to run the
same checks on PostgreSQL; the target database's public schema is wiped first.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
import sqlalchemy as sa

ROOT = Path(__file__).resolve().parents[2]
UPGRADE_FROM = ("d3a6b8c1e275", "e1f2a3b4c5d6")  # supported older revisions: upgrade from each with data
PREVIOUS_REVISION = UPGRADE_FROM[-1]
URL = os.environ.get("MIGRATION_TEST_DATABASE_URL") or f"sqlite:///{ROOT / 'migration_test_tmp.db'}"
IS_SQLITE = URL.startswith("sqlite")


def alembic(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    env = {**os.environ, "DATABASE_URL": URL}
    res = subprocess.run([sys.executable, "-m", "alembic", *args], cwd=ROOT, env=env, capture_output=True, text=True)
    if check and res.returncode != 0:
        raise AssertionError(f"alembic {' '.join(args)} failed:\n{res.stdout}\n{res.stderr}")
    return res


@pytest.fixture()
def fresh_db():
    eng = sa.create_engine(URL)
    if IS_SQLITE:
        eng.dispose()
        Path(URL.removeprefix("sqlite:///")).unlink(missing_ok=True)
    else:
        with eng.begin() as c:
            c.execute(sa.text("DROP SCHEMA public CASCADE"))
            c.execute(sa.text("CREATE SCHEMA public"))
    yield sa.create_engine(URL)
    if IS_SQLITE:
        Path(URL.removeprefix("sqlite:///")).unlink(missing_ok=True)


def _filler(col: sa.Column):
    t = col.type
    if isinstance(t, sa.Boolean):
        return False
    if isinstance(t, (sa.Integer, sa.Numeric, sa.Float)):
        return 1
    if isinstance(t, sa.DateTime):
        return dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
    if isinstance(t, sa.JSON):
        return json.dumps({})
    length = getattr(t, "length", None) or 20
    return uuid.uuid4().hex[: min(length, 12)]  # unique, so UNIQUE columns (codes, numbers) do not collide


def insert_row(conn, meta: sa.MetaData, table: str, **values) -> dict:
    """Insert one row, filling required columns and creating any parent rows the foreign keys need."""
    tbl = meta.tables[table]
    row = dict(values)
    for col in tbl.columns:
        if col.name in row:
            continue
        if col.foreign_keys:
            if col.nullable:
                continue
            fk = next(iter(col.foreign_keys))
            parent = insert_row(conn, meta, fk.column.table.name)
            row[col.name] = parent[fk.column.name]
        elif col.primary_key:
            row[col.name] = str(uuid.uuid4())
        elif not col.nullable and col.server_default is None:
            row[col.name] = _filler(col)
    conn.execute(tbl.insert().values(**row))
    return row


def test_fresh_database_upgrades_to_head_and_matches_the_models(fresh_db):
    alembic("upgrade", "head")
    assert alembic("current").stdout.strip().endswith("(head)")
    check = alembic("check", check=False)
    assert check.returncode == 0, f"models and migrations have drifted:\n{check.stdout}\n{check.stderr}"


@pytest.mark.parametrize("start", UPGRADE_FROM)
def test_upgrade_from_older_revision_preserves_existing_data(fresh_db, start):
    alembic("upgrade", start)
    meta = sa.MetaData()
    meta.reflect(bind=fresh_db)
    with fresh_db.begin() as conn:
        claim = insert_row(conn, meta, "claims")
        evidence = insert_row(conn, meta, "evidence", claim_id=claim["id"])
        approval = insert_row(conn, meta, "approvals", claim_id=claim["id"])
        audit = insert_row(conn, meta, "audit_events", claim_id=claim["id"], event_hash="a" * 64, prev_event_hash="")
        outbox = insert_row(conn, meta, "outbox_events", idempotency_key="Event:legacy-key", status="published_mock")
        tool = insert_row(conn, meta, "tool_invocations", idempotency_key="tool-legacy-key")
    alembic("upgrade", "head")
    with fresh_db.connect() as conn:
        def one(table, id_):
            return conn.execute(sa.text(f"SELECT * FROM {table} WHERE id = :i"), {"i": id_}).mappings().one()

        assert one("claims", claim["id"]) is not None
        assert one("evidence", evidence["id"])["claim_id"] == claim["id"]
        assert one("approvals", approval["id"])["claim_id"] == claim["id"]
        assert one("audit_events", audit["id"])["event_hash"] == "a" * 64  # history is untouched; pre-sequence rows keep seq NULL
        assert one("audit_events", audit["id"])["seq"] is None
        assert one("outbox_events", outbox["id"])["idempotency_key"] == "Event:legacy-key"
        expected = "pending" if start == UPGRADE_FROM[0] else "published_mock"  # e1f2... converts never-delivered mock events to pending
        assert one("outbox_events", outbox["id"])["status"] == expected
        assert one("tool_invocations", tool["id"])["idempotency_key"] == "tool-legacy-key"


def test_head_can_be_rolled_back_and_reapplied(fresh_db):
    alembic("upgrade", "head")
    alembic("downgrade", "-1")
    assert "(head)" not in alembic("current").stdout
    alembic("downgrade", UPGRADE_FROM[0])
    assert UPGRADE_FROM[0] in alembic("current").stdout
    alembic("upgrade", "head")
    assert alembic("check", check=False).returncode == 0


def test_audit_triggers_are_installed_by_the_migration(fresh_db):
    alembic("upgrade", "head")
    with fresh_db.connect() as conn:
        if IS_SQLITE:
            names = {r[0] for r in conn.execute(sa.text("SELECT name FROM sqlite_master WHERE type='trigger'"))}
        else:
            names = {r[0] for r in conn.execute(sa.text("SELECT tgname FROM pg_trigger WHERE NOT tgisinternal"))}
    assert any("audit_events" in n for n in names) and any("audit_checkpoints" in n for n in names)


# --- startup guards --------------------------------------------------------------------------------------------------

def test_schema_status_detects_an_unmigrated_or_outdated_database(fresh_db):
    from services.claims.db import SchemaNotReadyError, assert_schema_current, schema_status

    assert schema_status(fresh_db)["ok"] is False  # empty database
    with pytest.raises(SchemaNotReadyError, match="alembic upgrade head"):
        assert_schema_current(fresh_db)
    alembic("upgrade", PREVIOUS_REVISION)
    assert schema_status(fresh_db)["ok"] is False  # older revision
    alembic("upgrade", "head")
    assert schema_status(fresh_db)["ok"] is True
    assert_schema_current(fresh_db)


def test_demo_seed_and_reset_are_impossible_in_production(monkeypatch):
    from packages.config import get_settings
    from scripts.seed_demo import ensure_seeded, reset_and_seed, seed_all

    monkeypatch.setenv("APP_ENV", "production")
    get_settings.cache_clear()
    try:
        for fn in (ensure_seeded, reset_and_seed, seed_all):
            with pytest.raises(RuntimeError, match="disabled in production"):
                fn(None)  # refuses before touching the session
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()


def test_production_startup_does_not_create_schema(monkeypatch, tmp_path):
    """With APP_ENV=production, starting the app against an empty database must fail instead of creating tables."""
    db_file = tmp_path / "prod.db"
    env = {
        **os.environ,
        "APP_ENV": "production", "DEMO_AUTH_ENABLED": "false", "JWT_SECRET_KEY": "p" * 48,
        "DATABASE_URL": f"sqlite:///{db_file}",
    }
    code = (
        "from fastapi.testclient import TestClient\n"
        "from apps.api.main import app\n"
        "try:\n"
        "    with TestClient(app): pass\n"
        "except Exception as e:\n"
        "    print('STARTUP_REFUSED', type(e).__name__)\n"
    )
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True)
    assert "STARTUP_REFUSED SchemaNotReadyError" in out.stdout, out.stdout + out.stderr
    tables = sa.inspect(sa.create_engine(f"sqlite:///{db_file}")).get_table_names()
    assert tables == [], f"production startup must not create schema, found {tables}"


def test_ready_endpoint_reports_unmigrated_schema(client):
    # The shared test database is built from metadata (no alembic_version), so it is correctly reported as not ready.
    res = client.get("/ready")
    assert res.status_code == 503 and res.json()["ready"] is False
