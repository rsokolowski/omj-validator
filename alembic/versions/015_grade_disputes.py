"""Disputed grades ("Nie zgadzam się z oceną").

* grade_disputes: a student's message about a grade, the grader's answer and,
  when a higher score is proposed, the admin's decision.

Revision ID: 015
Revises: 014
Create Date: 2026-12-29
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# Revision identifiers, used by Alembic.
revision: str = "015"
down_revision: Union[str, None] = "014"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

OPEN = sa.text("status IN ('checking', 'waiting')")


def upgrade() -> None:
    op.create_table(
        "grade_disputes",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("submission_id", sa.String(length=8), nullable=False),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column("answer", sa.Text(), nullable=True),
        sa.Column("status", sa.String(length=10), nullable=False),
        sa.Column("score_before", sa.SmallInteger(), nullable=False),
        sa.Column("proposed_score", sa.SmallInteger(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("decided_at", sa.DateTime(), nullable=True),
        sa.Column("decided_by", sa.String(length=255), nullable=True),
        sa.ForeignKeyConstraint(["submission_id"], ["submissions.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_grade_disputes_submission_id", "grade_disputes", ["submission_id"])
    op.create_index(
        "uq_grade_disputes_open", "grade_disputes", ["submission_id"], unique=True,
        postgresql_where=OPEN, sqlite_where=OPEN,
    )


def downgrade() -> None:
    op.drop_index("uq_grade_disputes_open", table_name="grade_disputes")
    op.drop_index("ix_grade_disputes_submission_id", table_name="grade_disputes")
    op.drop_table("grade_disputes")
