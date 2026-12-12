"""add audiobookshelf accounts and progress

Revision ID: f8a9b0c1d2e5
Revises: e7f8a9b0c1d4
Create Date: 2026-12-12 06:00:00.000000+00:00

A user's Audiobookshelf connection, and the progress each video was last synced
at, so the Watch tab and Audiobookshelf can pick up where the other left off.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f8a9b0c1d2e5"
down_revision: str | None = "e7f8a9b0c1d4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "audiobookshelf_accounts",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("base_url", sa.String(512), nullable=False),
        sa.Column("token_encrypted", sa.LargeBinary(), nullable=False),
        sa.Column("last_verified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_synced_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("user_id", name="uq_audiobookshelf_account_user"),
    )
    op.create_table(
        "audiobookshelf_progress",
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("video_key", sa.String(255), primary_key=True),
        sa.Column("position_seconds", sa.Integer(), nullable=True),
        sa.Column("finished", sa.Boolean(), server_default=sa.text("false"), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("audiobookshelf_progress")
    op.drop_table("audiobookshelf_accounts")
