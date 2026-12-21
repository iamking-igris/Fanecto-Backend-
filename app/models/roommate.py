from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import JSON, Boolean, DateTime, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base


def _uuid() -> str:
    return str(uuid.uuid4())


class RoommateListing(Base):
    __tablename__ = "roommate_listings"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    creator_id: Mapped[str] = mapped_column(String(36), index=True)
    title: Mapped[str] = mapped_column(String(300), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    location: Mapped[str] = mapped_column(String(255), nullable=False)
    contribution_ngn: Mapped[int] = mapped_column(Integer, nullable=False)
    roommates_wanted: Mapped[int] = mapped_column(Integer, default=1)
    status: Mapped[str] = mapped_column(String(32), default="active", index=True)
    availability_confirmed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    availability_reminded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    amenities_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    gender_preference: Mapped[str | None] = mapped_column(String(32), nullable=True)
    move_in_date: Mapped[str | None] = mapped_column(String(32), nullable=True)
    school: Mapped[str | None] = mapped_column(String(200), nullable=True)
    campus: Mapped[str | None] = mapped_column(String(200), nullable=True)
    preferred_area: Mapped[str | None] = mapped_column(String(200), nullable=True)
    housing_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Poster's own gender. Distinct from gender_preference (who they want to live with).
    gender: Mapped[str | None] = mapped_column(String(32), nullable=True)
    age: Mapped[int | None] = mapped_column(Integer, nullable=True)
    occupation: Mapped[str | None] = mapped_column(String(120), nullable=True)
    level: Mapped[str | None] = mapped_column(String(64), nullable=True)
    images: Mapped[list | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class RoommateConnection(Base):
    __tablename__ = "roommate_connections"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    listing_id: Mapped[str] = mapped_column(String(36), index=True)
    seeker_id: Mapped[str] = mapped_column(String(36), index=True)
    creator_id: Mapped[str] = mapped_column(String(36), index=True)
    status: Mapped[str] = mapped_column(String(32), default="pending")  # pending|approved|checkout_pending|accepted|declined|expired|payment_review|legacy payment_pending
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    paid: Mapped[bool] = mapped_column(Boolean, default=False)
    chat_unlocked: Mapped[bool] = mapped_column(Boolean, default=False)
    payment_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    conversation_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
