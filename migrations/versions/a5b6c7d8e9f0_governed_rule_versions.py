"""governed rule versions (origin, approvals, effective interval, hash) and rule_applications

Revision ID: a5b6c7d8e9f0
Revises: f3a4b5c6d7e8
Create Date: 2026-12-10

Existing rule_versions rows become origin='demo_seed': they keep working outside production but are never production sign-off.
Downgrade drops the governance columns and the rule_applications table (loses approvals and the per-decision rule record).
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "a5b6c7d8e9f0"
down_revision: Union[str, None] = "f3a4b5c6d7e8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("rule_versions") as batch:
        batch.add_column(sa.Column("origin", sa.String(16), nullable=False, server_default="demo_seed"))
        batch.add_column(sa.Column("tenant_id", sa.String(36), nullable=True))
        batch.add_column(sa.Column("product_scope", sa.String(64), nullable=False, server_default="*"))
        batch.add_column(sa.Column("effective_to", sa.DateTime(timezone=True), nullable=True))
        batch.add_column(sa.Column("content_hash", sa.String(64), nullable=False, server_default=""))
        batch.add_column(sa.Column("source_version", sa.String(64), nullable=False, server_default=""))
        batch.add_column(sa.Column("change_rationale", sa.Text, nullable=False, server_default=""))
        batch.add_column(sa.Column("maker_id", sa.String(64), nullable=True))
        batch.add_column(sa.Column("approvals", sa.JSON, nullable=False, server_default="[]"))
        batch.add_column(sa.Column("validation", sa.JSON, nullable=True))
        batch.add_column(sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()))
    op.create_index("ix_rule_versions_tenant_id", "rule_versions", ["tenant_id"])
    op.create_table(
        "rule_applications",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("tenant_id", sa.String(36), nullable=False, index=True),
        sa.Column("claim_id", sa.String(36), nullable=False, index=True),
        sa.Column("decision", sa.String(64), nullable=False),
        sa.Column("rule_id", sa.String(64), nullable=False, index=True),
        sa.Column("rule_version_id", sa.String(36), nullable=True),
        sa.Column("version", sa.String(32), nullable=False),
        sa.Column("content_hash", sa.String(64), nullable=False),
        sa.Column("origin", sa.String(16), nullable=False),
        sa.Column("as_of", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("rule_applications")
    op.drop_index("ix_rule_versions_tenant_id", table_name="rule_versions")
    with op.batch_alter_table("rule_versions") as batch:
        for col in ("created_at", "validation", "approvals", "maker_id", "change_rationale", "source_version", "content_hash",
                    "effective_to", "product_scope", "tenant_id", "origin"):
            batch.drop_column(col)
