"""add watch progress ends

Revision ID: a9b0c1d2e3f7
Revises: f8a9b0c1d2e5
Create Date: 2026-12-12 07:00:00.000000+00:00

Why a video's resume point last went away (finished, or moved back to the
start), so the Audiobookshelf sync doesn't mark a restarted video finished.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a9b0c1d2e3f7"
down_revision: str | None = "f8a9b0c1d2e5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "watch_progress_ends",
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("video_key", sa.String(255), primary_key=True),
        sa.Column("finished", sa.Boolean(), nullable=False),
        sa.Column("ended_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("watch_progress_ends")
