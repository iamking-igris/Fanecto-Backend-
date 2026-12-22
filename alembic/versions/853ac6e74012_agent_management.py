"""Property-specific agent agreements and frozen commission."""
from alembic import op
import sqlalchemy as sa

revision = "853ac6e74012"
down_revision = "4da3c91ef710"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("agent_agreements", sa.Column("property_id", sa.String(36), nullable=True))
    op.create_index("ix_agent_agreements_property_id", "agent_agreements", ["property_id"])
    op.add_column("agent_agreements", sa.Column("proposer_id", sa.String(36), nullable=True))
    op.add_column("agent_agreements", sa.Column("version", sa.Integer(), server_default="1", nullable=False))
    op.add_column("agent_agreements", sa.Column("history_json", sa.Text(), nullable=True))
    op.add_column("rent_payment_requests", sa.Column("management_agent_id", sa.String(36), nullable=True))
    op.add_column("rent_payment_requests", sa.Column("management_commission", sa.Integer(), nullable=True))
    op.add_column("payments", sa.Column("management_commission", sa.Integer(), nullable=True))


def downgrade():
    op.drop_column("payments", "management_commission")
    op.drop_column("rent_payment_requests", "management_commission")
    op.drop_column("rent_payment_requests", "management_agent_id")
    op.drop_column("agent_agreements", "history_json")
    op.drop_column("agent_agreements", "version")
    op.drop_column("agent_agreements", "proposer_id")
    op.drop_index("ix_agent_agreements_property_id", table_name="agent_agreements")
    op.drop_column("agent_agreements", "property_id")
