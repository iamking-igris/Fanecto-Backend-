"""add profile and roommate listing fields

Revision ID: c3e8a1b74d09
Revises: f6b3d2a91c48
Create Date: 2026-12-17 22:20:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "c3e8a1b74d09"
down_revision: Union[str, Sequence[str], None] = "f6b3d2a91c48"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add nullable profile, identity, and roommate columns.

    Every new column is nullable and has no server default, so existing
    users and roommate listings are left unchanged. SQLite and PostgreSQL
    both accept these ADD COLUMN statements without rewriting row data.
    """
    op.add_column("users", sa.Column("bio", sa.Text(), nullable=True))
    op.add_column("users", sa.Column("school", sa.String(length=200), nullable=True))
    op.add_column("users", sa.Column("campus", sa.String(length=200), nullable=True))
    op.add_column("users", sa.Column("area", sa.String(length=128), nullable=True))
    op.add_column("users", sa.Column("city", sa.String(length=128), nullable=True))
    op.add_column(
        "users",
        sa.Column("identity_document_object_key", sa.String(length=512), nullable=True),
    )
    op.add_column(
        "users",
        sa.Column("identity_document_label", sa.String(length=200), nullable=True),
    )

    op.add_column(
        "roommate_listings", sa.Column("school", sa.String(length=200), nullable=True)
    )
    op.add_column(
        "roommate_listings", sa.Column("campus", sa.String(length=200), nullable=True)
    )
    op.add_column(
        "roommate_listings",
        sa.Column("preferred_area", sa.String(length=200), nullable=True),
    )
    op.add_column(
        "roommate_listings",
        sa.Column("housing_type", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "roommate_listings", sa.Column("gender", sa.String(length=32), nullable=True)
    )
    op.add_column("roommate_listings", sa.Column("age", sa.Integer(), nullable=True))
    op.add_column(
        "roommate_listings",
        sa.Column("occupation", sa.String(length=120), nullable=True),
    )
    op.add_column(
        "roommate_listings", sa.Column("level", sa.String(length=64), nullable=True)
    )
    op.add_column("roommate_listings", sa.Column("images", sa.JSON(), nullable=True))


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("roommate_listings", "images")
    op.drop_column("roommate_listings", "level")
    op.drop_column("roommate_listings", "occupation")
    op.drop_column("roommate_listings", "age")
    op.drop_column("roommate_listings", "gender")
    op.drop_column("roommate_listings", "housing_type")
    op.drop_column("roommate_listings", "preferred_area")
    op.drop_column("roommate_listings", "campus")
    op.drop_column("roommate_listings", "school")

    op.drop_column("users", "identity_document_label")
    op.drop_column("users", "identity_document_object_key")
    op.drop_column("users", "city")
    op.drop_column("users", "area")
    op.drop_column("users", "campus")
    op.drop_column("users", "school")
    op.drop_column("users", "bio")
