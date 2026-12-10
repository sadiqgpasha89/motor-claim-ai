"""OCR provenance on evidence, value state on extracted facts, append-only fact change history

Revision ID: c7d8e9f0a1b2
Revises: b6c7d8e9f0a1
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "c7d8e9f0a1b2"
down_revision = "b6c7d8e9f0a1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("evidence") as b:
        b.add_column(sa.Column("ocr_engine", sa.String(60), nullable=True))
        b.add_column(sa.Column("ocr_engine_version", sa.String(80), nullable=True))
        b.add_column(sa.Column("ocr_text_sha256", sa.String(64), nullable=True))
        b.add_column(sa.Column("page_count", sa.Integer(), nullable=False, server_default="1"))
        b.add_column(sa.Column("ocr_pages", sa.JSON(), nullable=True))
        b.add_column(sa.Column("extraction_review", sa.JSON(), nullable=True))
    with op.batch_alter_table("extracted_facts") as b:
        b.add_column(sa.Column("value_state", sa.String(24), nullable=False, server_default="ocr_extracted"))
        b.add_column(sa.Column("source", sa.String(24), nullable=True))
        b.add_column(sa.Column("needs_review", sa.Boolean(), nullable=False, server_default=sa.false()))
        b.add_column(sa.Column("review_reason", sa.String(60), nullable=True))
    # A regex match was never verification. Old "verified" rows are cross-checked at best. Rows a person touched are user-corrected.
    op.execute("UPDATE extracted_facts SET validation_status='cross_checked', value_state='cross_checked' WHERE validation_status='verified' AND verified_by IS NULL")
    op.execute("UPDATE extracted_facts SET value_state='user_corrected' WHERE verified_by IS NOT NULL")
    op.create_table(
        "extracted_fact_changes",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("tenant_id", sa.String(36), nullable=False),
        sa.Column("claim_id", sa.String(36), sa.ForeignKey("claims.id"), nullable=False),
        sa.Column("evidence_id", sa.String(36), sa.ForeignKey("evidence.id"), nullable=False),
        sa.Column("fact_id", sa.String(36), sa.ForeignKey("extracted_facts.id"), nullable=False),
        sa.Column("field_name", sa.String(80), nullable=False),
        sa.Column("action", sa.String(24), nullable=False),
        sa.Column("previous_value", sa.String(300), nullable=True),
        sa.Column("new_value", sa.String(300), nullable=True),
        sa.Column("previous_state", sa.String(24), nullable=False),
        sa.Column("new_state", sa.String(24), nullable=False),
        sa.Column("reason", sa.String(300), nullable=False, server_default=""),
        sa.Column("actor_id", sa.String(36), nullable=False),
        sa.Column("actor_role", sa.String(40), nullable=False),
        sa.Column("evidence_sha256", sa.String(64), nullable=False),
        sa.Column("ocr_engine", sa.String(60), nullable=True),
        sa.Column("ocr_engine_version", sa.String(80), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    for col in ("tenant_id", "claim_id", "evidence_id", "fact_id"):
        op.create_index(f"ix_extracted_fact_changes_{col}", "extracted_fact_changes", [col])


def downgrade() -> None:
    op.drop_table("extracted_fact_changes")
    with op.batch_alter_table("extracted_facts") as b:
        for c in ("review_reason", "needs_review", "source", "value_state"):
            b.drop_column(c)
    with op.batch_alter_table("evidence") as b:
        for c in ("extraction_review", "ocr_pages", "page_count", "ocr_text_sha256", "ocr_engine_version", "ocr_engine"):
            b.drop_column(c)
