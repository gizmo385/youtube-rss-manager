"""add audiobookshelf library choice

Revision ID: b0c1d2e3f4a8
Revises: a9b0c1d2e3f7
Create Date: 2026-12-12 22:00:00.000000+00:00

Which Audiobookshelf podcast library a user's feeds go in, so each person can
have their own. Null keeps the old behaviour: the first one they can open.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b0c1d2e3f4a8"
down_revision: str | None = "a9b0c1d2e3f7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("audiobookshelf_accounts", sa.Column("library_id", sa.String(64), nullable=True))


def downgrade() -> None:
    op.drop_column("audiobookshelf_accounts", "library_id")
