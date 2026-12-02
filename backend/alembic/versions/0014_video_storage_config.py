"""Persist the private Telegram channel used by video teaching.

Revision ID: 0014_video_storage_config
Revises: 0013_class_join_code_secrets
Create Date: 2026-12-02
"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

revision: str = "0014_video_storage_config"
down_revision: Union[str, None] = "0013_class_join_code_secrets"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "video_storage_config",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("storage_chat_id", sa.BigInteger(), nullable=False),
        sa.Column("channel_title", sa.String(length=255), nullable=False, server_default=""),
        sa.Column(
            "configured_by_id",
            sa.Uuid(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("id = 1", name="ck_video_storage_config_singleton"),
    )


def downgrade() -> None:
    op.drop_table("video_storage_config")
