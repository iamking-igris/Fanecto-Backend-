"""Store optional Idempotency-Key values for listing creates.

Revision ID: b7e4c1a90d23
Revises: 853ac6e74012
"""
from alembic import op
import sqlalchemy as sa

revision = "b7e4c1a90d23"
down_revision = "853ac6e74012"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "property_create_idempotency",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("user_id", sa.String(length=36), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("property_id", sa.String(length=36), nullable=False),
        sa.Column("request_fingerprint", sa.String(length=64), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["property_id"], ["properties.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "user_id",
            "idempotency_key",
            name="uq_property_create_idempotency_user_key",
        ),
    )
    op.create_index(
        "ix_property_create_idempotency_user_id",
        "property_create_idempotency",
        ["user_id"],
    )
    op.create_index(
        "ix_property_create_idempotency_property_id",
        "property_create_idempotency",
        ["property_id"],
    )


def downgrade():
    op.drop_index(
        "ix_property_create_idempotency_property_id",
        table_name="property_create_idempotency",
    )
    op.drop_index(
        "ix_property_create_idempotency_user_id",
        table_name="property_create_idempotency",
    )
    op.drop_table("property_create_idempotency")
