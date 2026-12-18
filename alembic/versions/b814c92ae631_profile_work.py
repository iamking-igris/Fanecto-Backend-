"""Snapshot the listing team at rent capture and bind reviews to work."""
from alembic import op
import sqlalchemy as sa

revision = "b814c92ae631"
down_revision = "7d9c5b31af02"
branch_labels = None
depends_on = None


def upgrade():
    for role in ("owner", "agent"):
        column = f"rental_{role}_id"
        op.add_column("payments", sa.Column(column, sa.String(36), nullable=True))
        # Property membership is the only available source for pre-migration rentals.
        op.execute(f"""UPDATE payments SET {column} =
            (SELECT {role}_user_id FROM properties WHERE properties.id = payments.property_id)
            WHERE kind = 'rental'""")
        op.create_index(f"ix_payments_{column}", "payments", [column])
    op.add_column("reviews", sa.Column("work_id", sa.String(36), nullable=True))
    op.create_index("uq_provider_work", "reviews", ["target_user_id", "work_id"], unique=True)


def downgrade():
    op.drop_index("uq_provider_work", table_name="reviews")
    op.drop_column("reviews", "work_id")
    for role in ("owner", "agent"):
        op.drop_index(f"ix_payments_rental_{role}_id", table_name="payments")
        op.drop_column("payments", f"rental_{role}_id")
