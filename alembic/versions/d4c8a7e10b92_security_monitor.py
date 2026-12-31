"""Shared authentication rate limits and aggregate security monitoring."""
from alembic import op
import sqlalchemy as sa

revision = "d4c8a7e10b92"
down_revision = "ca7f19e6d820"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "security_rate_buckets",
        sa.Column("key", sa.String(64), primary_key=True),
        sa.Column("window_start", sa.BigInteger(), primary_key=True),
        sa.Column("hits", sa.Integer(), nullable=False),
    )
    op.create_index("ix_security_rate_buckets_window_start", "security_rate_buckets", ["window_start"])
    op.create_table(
        "security_counters",
        sa.Column("hour", sa.BigInteger(), primary_key=True),
        sa.Column("event", sa.String(40), primary_key=True),
        sa.Column("count", sa.BigInteger(), nullable=False),
        sa.Column("last_seen", sa.BigInteger(), nullable=False),
    )


def downgrade():
    op.drop_table("security_counters")
    op.drop_table("security_rate_buckets")
