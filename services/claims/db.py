from __future__ import annotations

from typing import Generator

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from packages.config import get_settings


class Base(DeclarativeBase):
    pass


def _build_engine():
    settings = get_settings()
    connect_args = {}
    if settings.database_url.startswith("sqlite"):
        connect_args = {"check_same_thread": False}
    return create_engine(settings.database_url, connect_args=connect_args, future=True)


engine = _build_engine()
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)


def _ensure_sqlite_claim_columns() -> None:
    """Safely adds additive columns to pre-existing local SQLite demo DBs."""
    if not str(engine.url).startswith("sqlite"):
        return
    inspector = inspect(engine)
    if "claims" not in inspector.get_table_names():
        return
    existing_cols = {c["name"] for c in inspector.get_columns("claims")}
    additive = {
        "risk_tier": "VARCHAR(16) NOT NULL DEFAULT 'MEDIUM'",
        "operational_path": "VARCHAR(32) NOT NULL DEFAULT 'standard'",
        "risk_score": "INTEGER NOT NULL DEFAULT 35",
        "fraud_signal_score": "NUMERIC(4, 3) NOT NULL DEFAULT 0.000",
        "multiple_vehicles_involved": "BOOLEAN NOT NULL DEFAULT 0",
        "involved_vehicles_count": "INTEGER NOT NULL DEFAULT 1",
        "legal_dispute": "BOOLEAN NOT NULL DEFAULT 0",
        "risk_assessment": "JSON",
        "risk_history": "JSON NOT NULL DEFAULT '[]'",
    }
    with engine.begin() as conn:
        for col, col_def in additive.items():
            if col not in existing_cols:
                conn.execute(text(f"ALTER TABLE claims ADD COLUMN {col} {col_def}"))


def _ensure_audit_columns() -> None:
    """Additive upgrade for databases created before audit sequence numbers existed."""
    inspector = inspect(engine)
    if "audit_events" not in inspector.get_table_names():
        return
    if "seq" not in {c["name"] for c in inspector.get_columns("audit_events")}:
        # Triggers block UPDATE/DELETE only, so the additive DDL is unaffected.
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE audit_events ADD COLUMN seq INTEGER"))
            conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS uq_audit_events_tenant_seq ON audit_events (tenant_id, seq)"))


def init_db() -> None:
    import services.claims.audit_guard as audit_guard
    import services.claims.models  # noqa: F401

    _ensure_audit_columns()
    Base.metadata.create_all(bind=engine)
    with engine.begin() as conn:
        audit_guard.install_audit_triggers(conn)
    _ensure_sqlite_claim_columns()


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


class SchemaNotReadyError(RuntimeError):
    pass


def schema_status(eng=None) -> dict:
    """Compare the database's Alembic revision with the code's head revision."""
    from pathlib import Path

    from alembic.config import Config
    from alembic.runtime.migration import MigrationContext
    from alembic.script import ScriptDirectory

    root = Path(__file__).resolve().parents[2]
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "migrations"))
    heads = set(ScriptDirectory.from_config(cfg).get_heads())
    with (eng or engine).connect() as conn:
        current = MigrationContext.configure(conn).get_current_heads()
    return {"current": sorted(current), "expected": sorted(heads), "ok": set(current) == heads}


def assert_schema_current(eng=None) -> None:
    """Production startup check: never create or alter schema; refuse to serve if migrations have not been applied."""
    status = schema_status(eng)
    if not status["ok"]:
        raise SchemaNotReadyError(
            f"Database schema revision {status['current'] or 'none'} does not match the application's {status['expected']}. "
            "Run `alembic upgrade head` as a separate deployment step before starting the API."
        )
