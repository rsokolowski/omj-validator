"""Photo fingerprints on submissions.

* submissions.photo_hashes: SHA-256 of each uploaded photo, so the same photos
  are not graded twice and a photo sent for another task is noticed.

Revision ID: 014
Revises: 013
Create Date: 2026-12-14
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# Revision identifiers, used by Alembic.
revision: str = "014"
down_revision: Union[str, None] = "013"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("submissions", sa.Column("photo_hashes", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("submissions", "photo_hashes")
