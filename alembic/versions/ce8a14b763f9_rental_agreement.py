"""Preserve signed rental offers and checkout reservations."""
from alembic import op
import sqlalchemy as sa

revision = "ce8a14b763f9"
down_revision = "b814c92ae631"
branch_labels = None
depends_on = None

table = "rent_payment_requests"
columns = {
    "conversation_id": sa.String(36), "property_title": sa.String(300),
    "provider_name": sa.String(200), "tenant_name": sa.String(200),
    "deposit": sa.Integer(), "months": sa.Integer(), "renewal_of": sa.String(36),
    "accepted_at": sa.DateTime(timezone=True), "reserved_until": sa.DateTime(timezone=True),
    "checkout_reference": sa.String(80), "checkout_url": sa.Text(),
}


def upgrade():
    for name, kind in columns.items():
        options = {"nullable": False, "server_default": "0"} if name == "deposit" else {"nullable": True}
        op.add_column(table, sa.Column(name, kind, **options))
    for key in ("conversation_id", "renewal_of", "checkout_reference"):
        op.create_index(f"ix_{table}_{key}", table, [key], unique=key == "checkout_reference")
    # Never silently change a standing offer, or rewrite historical charges.
    op.execute("UPDATE rent_payment_requests SET status='superseded' WHERE status='awaiting_payment'")


def downgrade():
    op.execute("UPDATE rent_payment_requests SET status='cancelled' WHERE months IS NOT NULL "
               "AND status IN ('awaiting_acceptance','awaiting_payment')")
    op.execute("UPDATE rent_payment_requests SET status='awaiting_payment' WHERE status='superseded' AND months IS NULL")
    for key in ("conversation_id", "renewal_of", "checkout_reference"):
        op.drop_index(f"ix_{table}_{key}", table_name=table)
    for name in reversed(columns):
        op.drop_column(table, name)
