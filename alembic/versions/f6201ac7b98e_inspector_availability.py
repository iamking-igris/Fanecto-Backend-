"""Persist inspector weekly availability.

Revision ID: f6201ac7b98e
Revises: ea47d021c6b2
"""
from alembic import op
import sqlalchemy as sa

revision = "f6201ac7b98e"
down_revision = "ea47d021c6b2"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("users", sa.Column("inspector_weekly_schedule", sa.JSON(), nullable=True))
    op.add_column("users", sa.Column("inspector_availability_updated_at", sa.DateTime(timezone=True), nullable=True))


def downgrade():
    op.drop_column("users", "inspector_availability_updated_at")
    op.drop_column("users", "inspector_weekly_schedule")
