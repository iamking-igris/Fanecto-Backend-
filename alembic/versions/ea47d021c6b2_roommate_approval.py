"""Roommate approval deadlines and availability confirmation.

Revision ID: ea47d021c6b2
Revises: d312f8bd204e
"""
from alembic import op
import sqlalchemy as sa

revision = "ea47d021c6b2"
down_revision = "d312f8bd204e"
branch_labels = None
depends_on = None


def upgrade():
    # Existing listings receive a full confirmation window from deployment.
    if op.get_bind().dialect.name == "sqlite":
        # SQLite cannot add a non-constant DEFAULT to a populated table.
        with op.batch_alter_table("roommate_listings", recreate="always") as batch:
            batch.add_column(sa.Column("availability_confirmed_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False))
    else:
        op.add_column("roommate_listings", sa.Column("availability_confirmed_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False))
    op.add_column("roommate_listings", sa.Column("availability_reminded_at", sa.DateTime(timezone=True), nullable=True))
    # Keep paid connections intact; old unpaid checkouts may still be
    # reconciled/refunded, but cannot unlock chat without prior approval.
    op.add_column("roommate_connections", sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True))
    op.execute("UPDATE roommate_connections SET status = 'expired' WHERE status = 'payment_pending' AND paid = false")


def downgrade():
    op.drop_column("roommate_connections", "expires_at")
    op.drop_column("roommate_listings", "availability_reminded_at")
    op.drop_column("roommate_listings", "availability_confirmed_at")
