from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import DateTime, Index, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base


def _uuid() -> str:
    return str(uuid.uuid4())


class PlatformSetting(Base):
    __tablename__ = "platform_settings"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default="default")
    values_json: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_by_id: Mapped[str | None] = mapped_column(String(36), nullable=True)


class PlatformSettingChange(Base):
    __tablename__ = "platform_setting_changes"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    actor_id: Mapped[str | None] = mapped_column(String(36), index=True, nullable=True)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    changes_json: Mapped[str] = mapped_column(Text, nullable=False)


class Dispute(Base):
    __tablename__ = "disputes"
    __table_args__ = (
        UniqueConstraint("legacy_source", "legacy_id", name="uq_dispute_legacy"),
        Index("ix_disputes_status", "status"),
        Index("ix_disputes_opened_by_id", "opened_by_id"),
        Index("ix_disputes_against_user_id", "against_user_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    type: Mapped[str] = mapped_column(String(16), nullable=False, default="dispute")
    category: Mapped[str] = mapped_column(String(32), nullable=False, default="other")
    subject: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="open")
    priority: Mapped[str] = mapped_column(String(16), nullable=False, default="normal")
    opened_by_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    against_user_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    property_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    inspection_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    payment_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    agreement_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    review_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    message_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    evidence_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    amount_at_stake: Mapped[int | None] = mapped_column(Integer, nullable=True)
    assigned_to_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    resolution_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    legacy_source: Mapped[str | None] = mapped_column(String(32), nullable=True)
    legacy_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
    last_activity_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class DisputeEvent(Base):
    __tablename__ = "dispute_events"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    dispute_id: Mapped[str] = mapped_column(String(36), index=True, nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    author_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    visibility: Mapped[str] = mapped_column(String(16), nullable=False, default="parties")
    evidence_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
