"""Private, role-specific verification submissions; separate from public badges."""
import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, Integer, JSON, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column
from app.database.base import Base


class TrustReview(Base):
    __tablename__ = "trust_reviews"
    __table_args__ = (UniqueConstraint("user_id", "role", "scope", name="uq_trust_subject"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    user_id: Mapped[str] = mapped_column(String(36), index=True)
    role: Mapped[str] = mapped_column(String(32))
    scope: Mapped[str] = mapped_column(String(36))  # 'identity' or property ID
    status: Mapped[str] = mapped_column(String(24), index=True, default="pending")
    documents: Mapped[list] = mapped_column(JSON)
    history: Mapped[list] = mapped_column(JSON, default=list)
    business_registered: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    revision: Mapped[int] = mapped_column(Integer, default=1)
    submitted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reviewed_by: Mapped[str | None] = mapped_column(String(36), nullable=True)
    training_confirmed: Mapped[bool] = mapped_column(Boolean, default=False)
