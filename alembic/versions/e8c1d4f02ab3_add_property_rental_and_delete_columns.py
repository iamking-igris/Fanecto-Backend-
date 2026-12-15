"""add property rental and delete columns

Revision ID: e8c1d4f02ab3
Revises: c4a8e1b09d27
Create Date: 2026-12-15 22:40:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "e8c1d4f02ab3"
down_revision: Union[str, Sequence[str], None] = "c4a8e1b09d27"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add nullable tenancy and soft-delete columns.

    Existing rows stay as they are: rented_by_user_id, rented_at, and
    deleted_at are null, and status is untouched. Listing status is a
    string, not a Postgres enum, so "unpublished", "rented", and "deleted"
    need no type change.
    """
    op.add_column(
        "properties",
        sa.Column("rented_by_user_id", sa.String(length=36), nullable=True),
    )
    op.add_column(
        "properties",
        sa.Column("rented_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "properties",
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_properties_rented_by_user_id",
        "properties",
        ["rented_by_user_id"],
        unique=False,
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index("ix_properties_rented_by_user_id", table_name="properties")
    op.drop_column("properties", "deleted_at")
    op.drop_column("properties", "rented_at")
    op.drop_column("properties", "rented_by_user_id")
