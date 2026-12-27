"""Account email links and transactional outbox."""
import sqlalchemy as sa
from alembic import op

revision = "b8a2f06d4e19"
down_revision = "a9c2e1f8b604"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("users", sa.Column("email_updates", sa.Boolean(), nullable=False, server_default=sa.true()))
    op.add_column("users", sa.Column("auth_version", sa.Integer(), nullable=False, server_default="0"))
    op.create_table("account_email_tokens",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("user_id", sa.String(36), nullable=False),
        sa.Column("purpose", sa.String(16), nullable=False),
        sa.Column("token_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("email", sa.String(320), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True)))
    op.create_index("ix_account_email_tokens_user_id", "account_email_tokens", ["user_id"])
    op.create_table("email_jobs",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("user_id", sa.String(36), nullable=False),
        sa.Column("category", sa.String(32), nullable=False),
        sa.Column("subject", sa.String(200), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("path", sa.String(500)),
        sa.Column("token_id", sa.String(64)),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("sent_at", sa.DateTime(timezone=True)))
    for col in ("user_id", "status", "next_attempt_at"):
        op.create_index("ix_email_jobs_" + col, "email_jobs", [col])


def downgrade():
    op.drop_table("email_jobs")
    op.drop_table("account_email_tokens")
    op.drop_column("users", "auth_version")
    op.drop_column("users", "email_updates")
