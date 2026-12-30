"""Store WebP thumb and medium keys for listing photos and avatars.

Revision ID: a3c91e70b4d2
Revises: f7a8c1d2e390
"""

import sqlalchemy as sa
from alembic import op

revision = "a3c91e70b4d2"
down_revision = "f7a8c1d2e390"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "property_images",
        sa.Column("thumb_object_key", sa.String(length=512), nullable=True),
    )
    op.add_column(
        "property_images",
        sa.Column("medium_object_key", sa.String(length=512), nullable=True),
    )
    op.add_column(
        "users",
        sa.Column("avatar_thumb_object_key", sa.String(length=512), nullable=True),
    )
    op.add_column(
        "users",
        sa.Column("avatar_medium_object_key", sa.String(length=512), nullable=True),
    )


def downgrade():
    op.drop_column("users", "avatar_medium_object_key")
    op.drop_column("users", "avatar_thumb_object_key")
    op.drop_column("property_images", "medium_object_key")
    op.drop_column("property_images", "thumb_object_key")
