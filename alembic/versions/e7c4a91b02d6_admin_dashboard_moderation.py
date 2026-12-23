"""Admin dashboard: ban/suspend fields, support conversation links, nullable FKs.

Revision ID: e7c4a91b02d6
Revises: d4a91c07e2b8
"""
from alembic import op
import sqlalchemy as sa

revision = "e7c4a91b02d6"
down_revision = "d4a91c07e2b8"
branch_labels = None
depends_on = None


def _nullable(table: str, column: str, existing_type) -> None:
    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        with op.batch_alter_table(table, recreate="always") as batch:
            batch.alter_column(column, existing_type=existing_type, nullable=True)
    else:
        op.alter_column(table, column, existing_type=existing_type, nullable=True)


def upgrade():
    op.add_column("users", sa.Column("suspended_until", sa.DateTime(timezone=True), nullable=True))
    op.add_column("users", sa.Column("status_reason", sa.Text(), nullable=True))
    op.add_column("support_tickets", sa.Column("conversation_id", sa.String(36), nullable=True))
    op.add_column("support_tickets", sa.Column("last_reply_at", sa.DateTime(timezone=True), nullable=True))
    op.create_index("ix_support_tickets_conversation_id", "support_tickets", ["conversation_id"])

    # Financial and legal rows survive a hard delete with the user FK cleared.
    _nullable("payments", "payer_id", sa.String(36))
    _nullable("inspections", "seeker_id", sa.String(36))
    _nullable("inspections", "inspector_id", sa.String(36))
    _nullable("messages", "sender_id", sa.String(36))
    _nullable("reviews", "author_id", sa.String(36))
    _nullable("reviews", "target_user_id", sa.String(36))
    _nullable("payout_accounts", "user_id", sa.String(36))
    _nullable("rental_incidents", "user_id", sa.String(36))
    _nullable("agent_agreements", "landlord_id", sa.String(36))
    _nullable("agent_agreements", "agent_id", sa.String(36))
    _nullable("rent_payment_requests", "from_user_id", sa.String(36))
    _nullable("rent_payment_requests", "to_user_id", sa.String(36))
    _nullable("properties", "owner_user_id", sa.String(36))
    _nullable("support_tickets", "user_id", sa.String(36))
    _nullable("notifications", "user_id", sa.String(36))


def downgrade():
    op.drop_index("ix_support_tickets_conversation_id", table_name="support_tickets")
    op.drop_column("support_tickets", "last_reply_at")
    op.drop_column("support_tickets", "conversation_id")
    op.drop_column("users", "status_reason")
    op.drop_column("users", "suspended_until")
