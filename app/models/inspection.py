from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base


def _uuid() -> str:
    return str(uuid.uuid4())


class Inspection(Base):
    __tablename__ = "inspections"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    property_id: Mapped[str] = mapped_column(ForeignKey("properties.id"), index=True)
    seeker_id: Mapped[str | None] = mapped_column(String(36), index=True, nullable=True)
    inspector_id: Mapped[str | None] = mapped_column(String(36), index=True, nullable=True)
    status: Mapped[str] = mapped_column(String(64), default="requested", index=True)
    fee_total: Mapped[int] = mapped_column(Integer, default=0)  # NGN after paid quote
    scheduled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    chat_unlocked: Mapped[bool] = mapped_column(Boolean, default=False)
    property_authorization_status: Mapped[str] = mapped_column(String(32), default="not_required")
    report_status: Mapped[str] = mapped_column(String(32), default="not_submitted")
    payout_status: Mapped[str] = mapped_column(String(32), default="not_applicable")
    refund_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cancellation_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    client_rating: Mapped[int | None] = mapped_column(Integer, nullable=True)
    rating_comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    rating_submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    conversation_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    suggested_scheduled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    suggested_by_user_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    suggested_by_role: Mapped[str | None] = mapped_column(String(32), nullable=True)
    suggested_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    reschedule_status: Mapped[str] = mapped_column(String(32), default="none", server_default="none")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class InspectionQuote(Base):
    __tablename__ = "inspection_quotes"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    inspection_id: Mapped[str] = mapped_column(ForeignKey("inspections.id"), index=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    inspection_fee: Mapped[int] = mapped_column(Integer, nullable=False)
    transport_fee: Mapped[int] = mapped_column(Integer, default=0)
    other_fee: Mapped[int] = mapped_column(Integer, default=0)
    other_label: Mapped[str | None] = mapped_column(String(200), nullable=True)
    total_payable: Mapped[int] = mapped_column(Integer, nullable=False)
    fanecto_share: Mapped[int] = mapped_column(Integer, nullable=False)
    inspector_share: Mapped[int] = mapped_column(Integer, nullable=False)
    scheduled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    status: Mapped[str] = mapped_column(String(32), default="awaiting_student", index=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    superseded_by: Mapped[str | None] = mapped_column(String(36), nullable=True)
    payment_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    responded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class InspectionAccessAuthorization(Base):
    __tablename__ = "inspection_access_authorizations"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    inspection_id: Mapped[str] = mapped_column(ForeignKey("inspections.id"), index=True)
    actor_user_id: Mapped[str] = mapped_column(String(36), nullable=False)
    actor_role: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="pending")
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    suggested_scheduled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class InspectionReport(Base):
    __tablename__ = "inspection_reports"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    inspection_id: Mapped[str] = mapped_column(ForeignKey("inspections.id"), unique=True, index=True)
    inspector_id: Mapped[str] = mapped_column(String(36), nullable=False)
    body_json: Mapped[str] = mapped_column(Text, nullable=False)  # structured report JSON
    submitted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
