"""Durable public contact inbox and reply history."""
from alembic import op
import sqlalchemy as sa

revision = "ca7f19e6d820"
down_revision = "c6f0b3e28a91"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "contact_enquiries",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("email", sa.String(320), nullable=False),
        sa.Column("topic", sa.String(180), nullable=False),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_contact_enquiries_status", "contact_enquiries", ["status"])
    op.create_index("ix_contact_enquiries_created_at", "contact_enquiries", ["created_at"])
    op.create_table(
        "contact_replies",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("enquiry_id", sa.String(36), sa.ForeignKey("contact_enquiries.id", ondelete="CASCADE"), nullable=False),
        sa.Column("actor_id", sa.String(36), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("sent_at", sa.DateTime(timezone=True)),
    )
    op.create_index("ix_contact_replies_enquiry_id", "contact_replies", ["enquiry_id"])


def downgrade():
    op.drop_table("contact_replies")
    op.drop_table("contact_enquiries")
