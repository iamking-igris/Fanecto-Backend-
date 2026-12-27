"""Add durable optional support case references to chat messages."""
from alembic import op
import sqlalchemy as sa

revision = "a9c2e1f8b604"
down_revision = "f4b8c21e90a7"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("messages", sa.Column("case_source", sa.String(16), nullable=True))
    op.add_column("messages", sa.Column("case_id", sa.String(36), nullable=True))


def downgrade():
    op.drop_column("messages", "case_id")
    op.drop_column("messages", "case_source")
