"""Role-specific trust reviews and safe launch hold.

Revision ID: a9f02c61b7d4
Revises: a3c91e70b4d2
"""
from alembic import op
import sqlalchemy as sa

revision = "a9f02c61b7d4"
down_revision = "a3c91e70b4d2"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "trust_reviews",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("user_id", sa.String(36), nullable=False),
        sa.Column("role", sa.String(32), nullable=False),
        sa.Column("scope", sa.String(36), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("documents", sa.JSON(), nullable=False),
        sa.Column("history", sa.JSON(), nullable=False),
        sa.Column("business_registered", sa.Boolean(), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("submitted_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reviewed_by", sa.String(36), nullable=True),
        sa.Column("training_confirmed", sa.Boolean(), nullable=False),
        sa.UniqueConstraint("user_id", "role", "scope", name="uq_trust_subject"),
    )
    op.create_index("ix_trust_reviews_user_id", "trust_reviews", ["user_id"])
    op.create_index("ix_trust_reviews_status", "trust_reviews", ["status"])
    # Old one-document approvals and the test-mode agent bypass do not establish
    # the new evidence standard. Preserve all underlying records, not publication.
    op.execute("UPDATE properties SET status = 'unpublished' WHERE status = 'published'")
    op.execute("UPDATE users SET verification_status = 'unverified', inspector_activated = false "
               "WHERE role IN ('student','seeker','landlord','agent','inspector')")


def downgrade():
    # Do not republish or reactivate accounts automatically on rollback.
    op.drop_table("trust_reviews")
