"""consent ledger, data-subject requests, retention schedules, legal holds

Revision ID: b6c7d8e9f0a1
Revises: a5b6c7d8e9f0
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "b6c7d8e9f0a1"
down_revision = "a5b6c7d8e9f0"
branch_labels = None
depends_on = None


def _dt(name: str, **kw):
    return sa.Column(name, sa.DateTime(timezone=True), **kw)


def upgrade() -> None:
    op.create_table(
        "consent_events",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("tenant_id", sa.String(36), nullable=False),
        sa.Column("subject_type", sa.String(16), nullable=False),
        sa.Column("subject_id", sa.String(36), nullable=False),
        sa.Column("channel", sa.String(16), nullable=False),
        sa.Column("purpose", sa.String(32), nullable=False),
        sa.Column("action", sa.String(12), nullable=False),
        sa.Column("wording_version", sa.String(48), nullable=False),
        sa.Column("source", sa.String(48), nullable=False),
        sa.Column("actor_id", sa.String(64), nullable=False),
        sa.Column("evidence_ref", sa.String(200), nullable=True),
        _dt("created_at", nullable=False),
    )
    op.create_index("ix_consent_events_tenant_id", "consent_events", ["tenant_id"])
    op.create_index("ix_consent_events_subject_id", "consent_events", ["subject_id"])
    op.create_index("ix_consent_events_created_at", "consent_events", ["created_at"])
    op.create_table(
        "data_subject_requests",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("tenant_id", sa.String(36), nullable=False),
        sa.Column("customer_id", sa.String(36), nullable=False),
        sa.Column("request_type", sa.String(16), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("details", sa.JSON, nullable=False),
        sa.Column("outcome", sa.JSON, nullable=True),
        sa.Column("rationale", sa.Text, nullable=True),
        sa.Column("requested_by", sa.String(64), nullable=False),
        sa.Column("handled_by", sa.String(64), nullable=True),
        _dt("due_at", nullable=False),
        _dt("created_at", nullable=False),
        _dt("closed_at", nullable=True),
    )
    op.create_index("ix_data_subject_requests_tenant_id", "data_subject_requests", ["tenant_id"])
    op.create_index("ix_data_subject_requests_customer_id", "data_subject_requests", ["customer_id"])
    op.create_table(
        "retention_schedules",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("tenant_id", sa.String(36), nullable=False),
        sa.Column("data_category", sa.String(32), nullable=False),
        sa.Column("jurisdiction", sa.String(8), nullable=False),
        sa.Column("retention_days", sa.Integer, nullable=False),
        sa.Column("action", sa.String(16), nullable=False),
        sa.Column("legal_basis", sa.String(300), nullable=False),
        _dt("effective_from", nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("maker_id", sa.String(64), nullable=False),
        sa.Column("approved_by", sa.String(64), nullable=True),
        _dt("approved_at", nullable=True),
        _dt("created_at", nullable=False),
    )
    op.create_index("ix_retention_schedules_tenant_id", "retention_schedules", ["tenant_id"])
    op.create_index("ix_retention_schedules_data_category", "retention_schedules", ["data_category"])
    op.create_table(
        "legal_holds",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("tenant_id", sa.String(36), nullable=False),
        sa.Column("scope_type", sa.String(16), nullable=False),
        sa.Column("scope_id", sa.String(36), nullable=False),
        sa.Column("reason", sa.Text, nullable=False),
        sa.Column("placed_by", sa.String(64), nullable=False),
        sa.Column("approved_by", sa.String(64), nullable=False),
        _dt("placed_at", nullable=False),
        sa.Column("released_by", sa.String(64), nullable=True),
        _dt("released_at", nullable=True),
    )
    op.create_index("ix_legal_holds_tenant_id", "legal_holds", ["tenant_id"])
    op.create_index("ix_legal_holds_scope_id", "legal_holds", ["scope_id"])
    with op.batch_alter_table("customers") as batch:
        batch.add_column(_dt("erased_at", nullable=True))
        batch.alter_column("consent_whatsapp", existing_type=sa.Boolean, server_default=sa.false())
        batch.alter_column("consent_sms", existing_type=sa.Boolean, server_default=sa.false())
        batch.alter_column("consent_email", existing_type=sa.Boolean, server_default=sa.false())
    # Flags that predate the ledger have no timestamp, wording or source, so they are not valid consent evidence. Reset them; customers must opt in again.
    op.execute("UPDATE customers SET consent_whatsapp = false, consent_sms = false, consent_email = false")
    op.execute("UPDATE claims SET whatsapp_consent = false")
    with op.batch_alter_table("communications") as batch:
        batch.add_column(sa.Column("lawful_basis", sa.String(32), nullable=True))
        batch.add_column(sa.Column("consent_event_id", sa.String(36), nullable=True))
        batch.add_column(_dt("redacted_at", nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("communications") as batch:
        for c in ("redacted_at", "consent_event_id", "lawful_basis"):
            batch.drop_column(c)
    with op.batch_alter_table("customers") as batch:
        batch.drop_column("erased_at")
    for t in ("legal_holds", "retention_schedules", "data_subject_requests", "consent_events"):
        op.drop_table(t)
