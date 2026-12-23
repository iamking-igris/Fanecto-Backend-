from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, Index, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base


def _uuid() -> str:
    return str(uuid.uuid4())


class Notification(Base):
    __tablename__ = "notifications"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    user_id: Mapped[str | None] = mapped_column(String(36), index=True, nullable=True)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    kind: Mapped[str] = mapped_column(String(64), default="general")
    link: Mapped[str | None] = mapped_column(String(500), nullable=True)
    read: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Review(Base):
    __tablename__ = "reviews"
    __table_args__ = (Index("uq_provider_work", "target_user_id", "work_id", unique=True),)
    work_id: Mapped[str | None] = mapped_column(String(36), nullable=True)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    author_id: Mapped[str | None] = mapped_column(String(36), index=True, nullable=True)
    target_user_id: Mapped[str | None] = mapped_column(String(36), index=True, nullable=True)
    target_role: Mapped[str] = mapped_column(String(32))  # landlord|agent|inspector
    inspection_id: Mapped[str | None] = mapped_column(String(36), index=True, nullable=True)
    rating: Mapped[int] = mapped_column(Integer, nullable=False)
    comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    hidden: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class SupportTicket(Base):
    __tablename__ = "support_tickets"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    user_id: Mapped[str | None] = mapped_column(String(36), index=True, nullable=True)
    category: Mapped[str] = mapped_column(String(64), nullable=False)
    subject: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    related_ref: Mapped[str | None] = mapped_column(String(128), nullable=True)
    status: Mapped[str] = mapped_column(String(32), default="submitted")
    conversation_id: Mapped[str | None] = mapped_column(String(36), index=True, nullable=True)
    last_reply_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class AuditLog(Base):
    __tablename__ = "audit_logs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    actor_id: Mapped[str | None] = mapped_column(String(36), index=True, nullable=True)
    action: Mapped[str] = mapped_column(String(128), nullable=False)
    target: Mapped[str] = mapped_column(String(255), nullable=False)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AgentAgreement(Base):
    __tablename__ = "agent_agreements"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    landlord_id: Mapped[str | None] = mapped_column(String(36), index=True, nullable=True)
    agent_id: Mapped[str | None] = mapped_column(String(36), index=True, nullable=True)
    property_id: Mapped[str | None] = mapped_column(String(36), index=True, nullable=True)
    proposer_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    version: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    history_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(32), default="draft")
    commission_value: Mapped[int] = mapped_column(Integer, default=0)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class RentPaymentRequest(Base):
    __tablename__ = "rent_payment_requests"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    property_id: Mapped[str] = mapped_column(String(36), index=True)
    from_user_id: Mapped[str | None] = mapped_column(String(36), index=True, nullable=True)
    to_user_id: Mapped[str | None] = mapped_column(String(36), index=True, nullable=True)
    annual_rent: Mapped[int] = mapped_column(Integer, nullable=False)
    fanecto_fee: Mapped[int] = mapped_column(Integer, nullable=False)
    total_payable: Mapped[int] = mapped_column(Integer, nullable=False)
    period_start: Mapped[str] = mapped_column(String(32), nullable=False)
    period_end: Mapped[str] = mapped_column(String(32), nullable=False)
    due_date: Mapped[str] = mapped_column(String(32), nullable=False)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(32), default="awaiting_acceptance")
    payment_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    conversation_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    property_title: Mapped[str | None] = mapped_column(String(300), nullable=True)
    provider_name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    tenant_name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    deposit: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    months: Mapped[int | None] = mapped_column(Integer, nullable=True)
    renewal_of: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reserved_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    checkout_reference: Mapped[str | None] = mapped_column(String(80), nullable=True, index=True, unique=True)
    checkout_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    management_agent_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    management_commission: Mapped[int | None] = mapped_column(Integer, nullable=True)
