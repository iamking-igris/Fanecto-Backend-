"""add property unit and listing fields

Revision ID: f6b3d2a91c48
Revises: e8c1d4f02ab3
Create Date: 2026-12-17 21:40:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "f6b3d2a91c48"
down_revision: Union[str, Sequence[str], None] = "e8c1d4f02ab3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add unit counts and the remaining listing-wizard columns.

    Existing rows are single-unit listings: total_units and available_units
    are filled with 1. The other columns stay null. SQLite and PostgreSQL
    both apply a constant integer default when a NOT NULL column is added,
    so `alembic upgrade head` does not rewrite existing status or rent data.
    """
    op.add_column(
        "properties",
        sa.Column("total_units", sa.Integer(), nullable=False, server_default=sa.text("1")),
    )
    op.add_column(
        "properties",
        sa.Column(
            "available_units", sa.Integer(), nullable=False, server_default=sa.text("1")
        ),
    )
    op.add_column("properties", sa.Column("toilets", sa.Integer(), nullable=True))
    op.add_column(
        "properties", sa.Column("service_charge", sa.Integer(), nullable=True)
    )
    op.add_column(
        "properties", sa.Column("available_from", sa.String(length=32), nullable=True)
    )
    op.add_column(
        "properties", sa.Column("furnished", sa.String(length=32), nullable=True)
    )
    op.add_column(
        "properties", sa.Column("video_url", sa.String(length=2048), nullable=True)
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("properties", "video_url")
    op.drop_column("properties", "furnished")
    op.drop_column("properties", "available_from")
    op.drop_column("properties", "service_charge")
    op.drop_column("properties", "toilets")
    op.drop_column("properties", "available_units")
    op.drop_column("properties", "total_units")
