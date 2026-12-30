"""Durable, short-lived Google OAuth flow state.

Revision ID: c6f0b3e28a91
Revises: a9f02c61b7d4
"""
from alembic import op
import sqlalchemy as sa

revision = "c6f0b3e28a91"
down_revision = "a9f02c61b7d4"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "google_oauth_flows",
        sa.Column("state_hash", sa.String(64), primary_key=True),
        sa.Column("browser_hash", sa.String(64), nullable=False),
        sa.Column("pkce_verifier", sa.String(128)),
        sa.Column("nonce", sa.String(64)),
        sa.Column("intent", sa.String(12), nullable=False),
        sa.Column("role", sa.String(32)),
        sa.Column("stage", sa.String(16), nullable=False),
        sa.Column("handoff_hash", sa.String(64), unique=True),
        sa.Column("claims", sa.JSON()),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_google_oauth_flows_expires_at", "google_oauth_flows", ["expires_at"])


def downgrade():
    op.drop_index("ix_google_oauth_flows_expires_at", table_name="google_oauth_flows")
    op.drop_table("google_oauth_flows")
