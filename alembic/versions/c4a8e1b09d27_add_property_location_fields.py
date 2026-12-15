"""add property location fields

Revision ID: c4a8e1b09d27
Revises: a1fec41a4bf5
Create Date: 2026-12-15 18:10:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "c4a8e1b09d27"
down_revision: Union[str, Sequence[str], None] = "a1fec41a4bf5"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_COORD_COLUMNS = ("latitude", "longitude")


def _set_coordinate_type(*, numeric: bool) -> None:
    """NUMERIC(10, 7) on PostgreSQL. SQLite has no in-place type change.

    Rebuilding `properties` to change the type would drop incoming foreign
    keys from property_images, saved_properties, and inspections. SQLite
    already stores these columns as IEEE floats, which hold 7 decimal places.
    Fresh SQLite databases created from the model use Numeric(10, 7) directly.
    """
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    new_type = sa.Numeric(10, 7) if numeric else sa.Float()
    old_type = sa.Float() if numeric else sa.Numeric(10, 7)
    cast = "numeric(10,7)" if numeric else "double precision"
    for name in _COORD_COLUMNS:
        op.alter_column(
            "properties",
            name,
            existing_type=old_type,
            type_=new_type,
            existing_nullable=True,
            postgresql_using=f"{name}::{cast}",
        )


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column("properties", sa.Column("city", sa.String(length=128), nullable=True))
    op.add_column(
        "properties",
        sa.Column("formatted_address", sa.String(length=500), nullable=True),
    )
    op.add_column(
        "properties",
        sa.Column("google_place_id", sa.String(length=512), nullable=True),
    )
    _set_coordinate_type(numeric=True)
    op.create_index(
        "ix_properties_latitude_longitude",
        "properties",
        ["latitude", "longitude"],
        unique=False,
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index("ix_properties_latitude_longitude", table_name="properties")
    _set_coordinate_type(numeric=False)
    op.drop_column("properties", "google_place_id")
    op.drop_column("properties", "formatted_address")
    op.drop_column("properties", "city")
