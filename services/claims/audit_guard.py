"""Append-only enforcement for the audit tables.

Two layers: an ORM guard (blocks UPDATE/DELETE through the application) and database triggers (block them for any
client, including ad-hoc SQL). A database owner can still drop a trigger, which is why the hash chain, sequence numbers
and externally stored signed checkpoints exist: they make that kind of tampering detectable.
"""
from __future__ import annotations

from sqlalchemy import event, text
from sqlalchemy.engine import Connection

from services.claims.models import AuditCheckpoint, AuditEvent

GUARDED_TABLES = ("audit_events", "audit_checkpoints")
_MESSAGE = "audit records are append-only"


class AuditImmutableError(RuntimeError):
    pass


def _block(_mapper, _connection, target):
    raise AuditImmutableError(f"{_MESSAGE}; {type(target).__name__} {getattr(target, 'id', '')} cannot be changed or deleted")


for _model in (AuditEvent, AuditCheckpoint):
    event.listen(_model, "before_update", _block)
    event.listen(_model, "before_delete", _block)


def install_audit_triggers(conn: Connection, tables: tuple[str, ...] = GUARDED_TABLES) -> None:
    """Idempotently create the database-level guards. Safe to call on every start."""
    dialect = conn.dialect.name
    for table in tables:
        if dialect == "sqlite":
            for op in ("UPDATE", "DELETE"):
                conn.execute(text(
                    f"CREATE TRIGGER IF NOT EXISTS trg_{table}_no_{op.lower()} BEFORE {op} ON {table} "
                    f"BEGIN SELECT RAISE(ABORT, '{_MESSAGE}'); END"
                ))
        elif dialect == "postgresql":
            conn.execute(text(
                f"CREATE OR REPLACE FUNCTION fn_{table}_append_only() RETURNS trigger AS $$ "
                f"BEGIN RAISE EXCEPTION '{_MESSAGE}'; END; $$ LANGUAGE plpgsql"
            ))
            conn.execute(text(f"DROP TRIGGER IF EXISTS trg_{table}_append_only ON {table}"))
            conn.execute(text(
                f"CREATE TRIGGER trg_{table}_append_only BEFORE UPDATE OR DELETE ON {table} "
                f"FOR EACH ROW EXECUTE FUNCTION fn_{table}_append_only()"
            ))


def drop_audit_triggers(conn: Connection) -> None:
    """Test/maintenance helper that simulates a privileged actor removing the guards."""
    if conn.dialect.name == "sqlite":
        for table in GUARDED_TABLES:
            for op in ("update", "delete"):
                conn.execute(text(f"DROP TRIGGER IF EXISTS trg_{table}_no_{op}"))
    elif conn.dialect.name == "postgresql":
        for table in GUARDED_TABLES:
            conn.execute(text(f"DROP TRIGGER IF EXISTS trg_{table}_append_only ON {table}"))


# Create the triggers whenever the tables are created (create_all, reset_and_seed, tests).
for _table in (AuditEvent.__table__, AuditCheckpoint.__table__):
    event.listen(_table, "after_create", lambda t, conn, **_kw: install_audit_triggers(conn, (t.name,)))
