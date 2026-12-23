"""Store inspection reschedule suggestions on the inspection row.

Revision ID: c8f2a91d04e7
Revises: b7e4c1a90d23
"""
from alembic import op
import sqlalchemy as sa

revision = "c8f2a91d04e7"
down_revision = "b7e4c1a90d23"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "inspections",
        sa.Column("suggested_scheduled_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "inspections",
        sa.Column("suggested_by_user_id", sa.String(length=36), nullable=True),
    )
    op.add_column(
        "inspections",
        sa.Column("suggested_by_role", sa.String(length=32), nullable=True),
    )
    op.add_column("inspections", sa.Column("suggested_note", sa.Text(), nullable=True))
    op.add_column(
        "inspections",
        sa.Column(
            "reschedule_status",
            sa.String(length=32),
            nullable=False,
            server_default="none",
        ),
    )


def downgrade():
    op.drop_column("inspections", "reschedule_status")
    op.drop_column("inspections", "suggested_note")
    op.drop_column("inspections", "suggested_by_role")
    op.drop_column("inspections", "suggested_by_user_id")
    op.drop_column("inspections", "suggested_scheduled_at")
