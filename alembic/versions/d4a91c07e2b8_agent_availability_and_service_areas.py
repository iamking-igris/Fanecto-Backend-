"""Persist agent weekly availability and profile service areas.

Revision ID: d4a91c07e2b8
Revises: c8f2a91d04e7
"""
from alembic import op
import sqlalchemy as sa

revision = "d4a91c07e2b8"
down_revision = "c8f2a91d04e7"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("users", sa.Column("service_areas", sa.JSON(), nullable=True))
    op.add_column("users", sa.Column("agent_availability", sa.JSON(), nullable=True))
    op.add_column(
        "users",
        sa.Column("agent_availability_updated_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade():
    op.drop_column("users", "agent_availability_updated_at")
    op.drop_column("users", "agent_availability")
    op.drop_column("users", "service_areas")
