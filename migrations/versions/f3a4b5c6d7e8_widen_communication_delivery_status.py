"""align schema with models: widen communications.delivery_status (24 -> 32), index ecosystem_coordinations.claim_id, widen rule_versions.source_reference (240 -> 500) and outbox_events.idempotency_key (100 -> 200); PostgreSQL rejected the longer real values

Revision ID: f3a4b5c6d7e8
Revises: e1f2a3b4c5d6
Create Date: 2026-12-10

Reversible. Downgrade fails if any delivery_status is longer than 24 any source_reference longer than 240 or any outbox idempotency_key longer than 100 characters; shorten them first.
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "f3a4b5c6d7e8"
down_revision: Union[str, None] = "e1f2a3b4c5d6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("communications") as batch:
        batch.alter_column("delivery_status", existing_type=sa.String(24), type_=sa.String(32), existing_nullable=False)
    op.create_index("ix_ecosystem_coordinations_claim_id", "ecosystem_coordinations", ["claim_id"])
    with op.batch_alter_table("rule_versions") as batch:
        batch.alter_column("source_reference", existing_type=sa.String(240), type_=sa.String(500), existing_nullable=False)
    with op.batch_alter_table("outbox_events") as batch:
        batch.alter_column("idempotency_key", existing_type=sa.String(100), type_=sa.String(200), existing_nullable=False)


def downgrade() -> None:
    with op.batch_alter_table("outbox_events") as batch:
        batch.alter_column("idempotency_key", existing_type=sa.String(200), type_=sa.String(100), existing_nullable=False)
    with op.batch_alter_table("rule_versions") as batch:
        batch.alter_column("source_reference", existing_type=sa.String(500), type_=sa.String(240), existing_nullable=False)
    op.drop_index("ix_ecosystem_coordinations_claim_id", table_name="ecosystem_coordinations")
    with op.batch_alter_table("communications") as batch:
        batch.alter_column("delivery_status", existing_type=sa.String(32), type_=sa.String(24), existing_nullable=False)
