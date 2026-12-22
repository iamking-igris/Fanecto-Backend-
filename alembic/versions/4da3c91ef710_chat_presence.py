"""Add chat presence privacy and last seen.

Revision ID: 4da3c91ef710
Revises: f6201ac7b98e
"""
from alembic import op
import sqlalchemy as sa

revision = "4da3c91ef710"
down_revision = "f6201ac7b98e"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "chat_presence",
        sa.Column("user_id", sa.String(36), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("visible", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade():
    op.drop_table("chat_presence")
