"""add persisted message likes, replies and conversation pins

Revision ID: 7d9c5b31af02
Revises: c3e8a1b74d09
"""
from alembic import op
import sqlalchemy as sa

revision = "7d9c5b31af02"
down_revision = "c3e8a1b74d09"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "message_likes",
        sa.Column("message_id", sa.String(36), sa.ForeignKey("messages.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("user_id", sa.String(36), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
    )
    op.create_table(
        "message_replies",
        sa.Column("message_id", sa.String(36), sa.ForeignKey("messages.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("reply_to_id", sa.String(36), sa.ForeignKey("messages.id", ondelete="CASCADE"), nullable=False),
    )
    op.create_table(
        "conversation_pins",
        sa.Column("conversation_id", sa.String(36), sa.ForeignKey("conversations.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("message_id", sa.String(36), sa.ForeignKey("messages.id", ondelete="CASCADE"), nullable=False),
        sa.Column("pinned_by_id", sa.String(36), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    )


def downgrade():
    op.drop_table("conversation_pins")
    op.drop_table("message_replies")
    op.drop_table("message_likes")
