"""Persistent account-scoped journey guide progress (existing accounts start incomplete)."""
import sqlalchemy as sa
from alembic import op

revision = "e5f7b0c189a2"
down_revision = "b8a2f06d4e19"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "journey_guide_progress",
        sa.Column("user_id", sa.String(36), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("role", sa.String(32), primary_key=True),
        sa.Column("version", sa.Integer(), primary_key=True),
        sa.Column("completed_steps", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade():
    op.drop_table("journey_guide_progress")
