"""audit sequence + signed checkpoints + append-only triggers, outbox leases, delivery attempts, SLA paused_at

Revision ID: e1f2a3b4c5d6
Revises: d3a6b8c1e275
Create Date: 2026-12-10

Irreversible parts: downgrade drops audit_checkpoints and delivery_attempts (data loss) and the audit sequence numbers.
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "e1f2a3b4c5d6"
down_revision: Union[str, None] = "d3a6b8c1e275"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("audit_events") as batch:
        batch.add_column(sa.Column("seq", sa.Integer, nullable=True))
        batch.create_unique_constraint("uq_audit_events_tenant_seq", ["tenant_id", "seq"])
    op.create_index("ix_audit_events_actor_id", "audit_events", ["actor_id"])
    op.create_table(
        "audit_checkpoints",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("tenant_id", sa.String(36), nullable=False, index=True),
        sa.Column("seq", sa.Integer, nullable=False),
        sa.Column("head_hash", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("signature", sa.String(64), nullable=False),
    )
    with op.batch_alter_table("outbox_events") as batch:
        batch.add_column(sa.Column("lease_owner", sa.String(64), nullable=True))
        batch.add_column(sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True))
        batch.add_column(sa.Column("published_at", sa.DateTime(timezone=True), nullable=True))
    op.create_index("ix_outbox_events_status", "outbox_events", ["status"])
    # Events written as "published_mock" were never really delivered; let the relay deliver them.
    op.execute("UPDATE outbox_events SET status = 'pending' WHERE status = 'published_mock'")
    op.create_table(
        "delivery_attempts",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("tenant_id", sa.String(36), nullable=False, index=True),
        sa.Column("delivery_id", sa.String(36), sa.ForeignKey("event_deliveries.id"), nullable=False, index=True),
        sa.Column("attempt_no", sa.Integer, nullable=False),
        sa.Column("outcome", sa.String(16), nullable=False),
        sa.Column("error", sa.Text, nullable=True),
        sa.Column("attempted_at", sa.DateTime(timezone=True), nullable=False),
    )
    with op.batch_alter_table("sla_timers") as batch:
        batch.add_column(sa.Column("paused_at", sa.DateTime(timezone=True), nullable=True))

    # Append-only guards. Imported here so the migration and the application use the same trigger definitions.
    from services.claims.audit_guard import install_audit_triggers

    install_audit_triggers(op.get_bind())


def downgrade() -> None:
    from services.claims.audit_guard import drop_audit_triggers

    drop_audit_triggers(op.get_bind())
    with op.batch_alter_table("sla_timers") as batch:
        batch.drop_column("paused_at")
    op.drop_table("delivery_attempts")
    op.drop_index("ix_outbox_events_status", table_name="outbox_events")
    with op.batch_alter_table("outbox_events") as batch:
        batch.drop_column("published_at")
        batch.drop_column("lease_expires_at")
        batch.drop_column("lease_owner")
    op.drop_table("audit_checkpoints")
    op.drop_index("ix_audit_events_actor_id", table_name="audit_events")
    with op.batch_alter_table("audit_events") as batch:
        batch.drop_constraint("uq_audit_events_tenant_seq", type_="unique")
        batch.drop_column("seq")
