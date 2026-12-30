from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base


def _uuid() -> str:
    return str(uuid.uuid4())


class Property(Base):
    __tablename__ = "properties"
    __table_args__ = (
        Index("ix_properties_latitude_longitude", "latitude", "longitude"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    owner_user_id: Mapped[str | None] = mapped_column(String(36), index=True, nullable=True)
    agent_user_id: Mapped[str | None] = mapped_column(String(36), index=True, nullable=True)
    title: Mapped[str] = mapped_column(String(300), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    property_type: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="draft", index=True)
    state: Mapped[str] = mapped_column(String(64), nullable=False)
    # Town/city label from the listing wizard. Distinct from `state`
    # (Abuja is the city, FCT is the state). Nullable for rows created
    # before this column existed.
    city: Mapped[str | None] = mapped_column(String(128), nullable=True)
    area: Mapped[str] = mapped_column(String(128), nullable=False)
    address_line: Mapped[str | None] = mapped_column(String(500), nullable=True)
    # Google's canonical address. The landlord's typed text stays in address_line.
    formatted_address: Mapped[str | None] = mapped_column(String(500), nullable=True)
    google_place_id: Mapped[str | None] = mapped_column(String(512), nullable=True)
    # ~1 cm at the equator. 3 digits before the decimal cover ±180.
    latitude: Mapped[Decimal | None] = mapped_column(Numeric(10, 7), nullable=True)
    longitude: Mapped[Decimal | None] = mapped_column(Numeric(10, 7), nullable=True)
    rent_amount: Mapped[int] = mapped_column(Integer, nullable=False)  # NGN integer
    rent_frequency: Mapped[str] = mapped_column(String(32), default="annually")
    bedrooms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    bathrooms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Rooms/units in this listing. Existing rows are single-unit (1 and 1).
    # A rent payment decrements available_units; the listing stays published
    # until available_units reaches 0.
    total_units: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    available_units: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    toilets: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Same NGN integer as rent_amount. Null when the landlord did not set one.
    service_charge: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Calendar date from the listing wizard (YYYY-MM-DD), same string style as
    # rent period fields. Null when move-in date was not collected.
    available_from: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # "furnished", "semi-furnished", or "unfurnished". Null when unset.
    furnished: Mapped[str | None] = mapped_column(String(32), nullable=True)
    video_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    amenities_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    verification_status: Mapped[str] = mapped_column(String(32), default="unverified")
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Set when a rent payment for this listing succeeds. Cleared when the
    # landlord relists it. Null on every row that has never been rented.
    rented_by_user_id: Mapped[str | None] = mapped_column(String(36), index=True, nullable=True)
    rented_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Soft delete. Status is also "deleted". Hidden from every list, including mine.
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class PropertyImage(Base):
    __tablename__ = "property_images"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    property_id: Mapped[str] = mapped_column(ForeignKey("properties.id"), index=True)
    object_key: Mapped[str] = mapped_column(String(512), nullable=False)
    thumb_object_key: Mapped[str | None] = mapped_column(String(512), nullable=True)
    medium_object_key: Mapped[str | None] = mapped_column(String(512), nullable=True)
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    is_cover: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class SavedProperty(Base):
    __tablename__ = "saved_properties"
    __table_args__ = (UniqueConstraint("user_id", "property_id", name="uq_saved_user_property"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    user_id: Mapped[str] = mapped_column(String(36), index=True)
    property_id: Mapped[str] = mapped_column(ForeignKey("properties.id"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PropertyCreateIdempotency(Base):
    """Maps an optional Idempotency-Key to the listing that create returned."""

    __tablename__ = "property_create_idempotency"
    __table_args__ = (
        UniqueConstraint(
            "user_id",
            "idempotency_key",
            name="uq_property_create_idempotency_user_key",
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    user_id: Mapped[str] = mapped_column(String(36), index=True, nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    property_id: Mapped[str] = mapped_column(ForeignKey("properties.id"), index=True, nullable=False)
    request_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
