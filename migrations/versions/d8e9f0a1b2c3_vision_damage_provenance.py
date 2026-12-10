"""Vision damage provenance on assessments and an append-only reviewer-correction history

Revision ID: d8e9f0a1b2c3
Revises: c7d8e9f0a1b2
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "d8e9f0a1b2c3"
down_revision = "c7d8e9f0a1b2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("damage_assessments") as b:
        b.add_column(sa.Column("evidence_basis", sa.String(40), nullable=False, server_default="claim_text_and_filename_heuristic"))
        b.add_column(sa.Column("decision_route", sa.String(24), nullable=False, server_default="human_review"))
        b.add_column(sa.Column("needs_human_confirmation", sa.Boolean(), nullable=False, server_default=sa.true()))
        b.add_column(sa.Column("model_provenance", sa.JSON(), nullable=True))
        b.alter_column("model_version", existing_type=sa.String(48), type_=sa.String(160), existing_nullable=False)
    op.create_table(
        "damage_assessment_changes",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("tenant_id", sa.String(36), nullable=False),
        sa.Column("claim_id", sa.String(36), sa.ForeignKey("claims.id"), nullable=False),
        sa.Column("assessment_id", sa.String(36), sa.ForeignKey("damage_assessments.id"), nullable=False),
        sa.Column("action", sa.String(24), nullable=False),
        sa.Column("previous", sa.JSON(), nullable=False),
        sa.Column("corrected", sa.JSON(), nullable=False),
        sa.Column("reason", sa.String(300), nullable=False, server_default=""),
        sa.Column("actor_id", sa.String(36), nullable=False),
        sa.Column("actor_role", sa.String(40), nullable=False),
        sa.Column("evidence_sha256s", sa.JSON(), nullable=False),
        sa.Column("model_version", sa.String(160), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    for col in ("tenant_id", "claim_id", "assessment_id"):
        op.create_index(f"ix_damage_assessment_changes_{col}", "damage_assessment_changes", [col])


def downgrade() -> None:
    op.drop_table("damage_assessment_changes")
    with op.batch_alter_table("damage_assessments") as b:
        b.alter_column("model_version", existing_type=sa.String(160), type_=sa.String(48), existing_nullable=False)
        for c in ("model_provenance", "needs_human_confirmation", "decision_route", "evidence_basis"):
            b.drop_column(c)
