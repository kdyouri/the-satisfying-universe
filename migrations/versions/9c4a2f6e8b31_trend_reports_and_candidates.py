"""Weekly trend reports and owner-approved category candidates

Revision ID: 9c4a2f6e8b31
Revises: 7d920bb1c441
"""

import sqlalchemy as sa
from alembic import op

revision = "9c4a2f6e8b31"
down_revision = "7d920bb1c441"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "trend_reports",
        sa.Column("week", sa.String(length=10), nullable=False),
        sa.Column("report", sa.JSON(), nullable=False),
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_trend_reports_created_at"), "trend_reports", ["created_at"])
    op.create_table(
        "trend_candidates",
        sa.Column("report_id", sa.String(length=36), nullable=False),
        sa.Column("category_key", sa.String(length=100), nullable=False),
        sa.Column("description", sa.String(length=1000), nullable=False),
        sa.Column("seeds", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["report_id"], ["trend_reports.id"]),
        sa.CheckConstraint("status IN ('proposed','approved','rejected')"),
    )
    op.create_index(op.f("ix_trend_candidates_created_at"), "trend_candidates", ["created_at"])
    op.create_index(op.f("ix_trend_candidates_status"), "trend_candidates", ["status"])


def downgrade():
    op.drop_index(op.f("ix_trend_candidates_status"), table_name="trend_candidates")
    op.drop_index(op.f("ix_trend_candidates_created_at"), table_name="trend_candidates")
    op.drop_table("trend_candidates")
    op.drop_index(op.f("ix_trend_reports_created_at"), table_name="trend_reports")
    op.drop_table("trend_reports")
