"""Rental chat safety decisions."""
from alembic import op
import sqlalchemy as sa

revision = "d312f8bd204e"
down_revision = "ce8a14b763f9"


def upgrade():
    op.create_table("rental_incidents",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("user_id", sa.String(36), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("thread", sa.String(36)),
        sa.Column("fingerprint", sa.String(64), unique=True),
        sa.Column("source", sa.String(24), nullable=False),
        sa.Column("reason", sa.String(300), nullable=False),
        sa.Column("evidence", sa.String(240), nullable=False),
        sa.Column("state", sa.String(20), nullable=False),
        sa.Column("created", sa.DateTime(timezone=True), nullable=False),
        sa.Column("decided", sa.DateTime(timezone=True)),
        sa.Column("appeal", sa.String(500)),
        sa.Column("resolution", sa.String(300)))
    op.create_index("ix_rental_incidents_user_id", "rental_incidents", ["user_id"])


def downgrade():
    op.drop_table("rental_incidents")
