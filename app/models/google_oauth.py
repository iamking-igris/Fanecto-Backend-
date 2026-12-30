"""Short-lived, single-use OAuth attempts shared by API workers."""
from datetime import datetime

from sqlalchemy import DateTime, Integer, JSON, String
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base


class GoogleOAuthFlow(Base):
    __tablename__ = "google_oauth_flows"

    state_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    browser_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    pkce_verifier: Mapped[str | None] = mapped_column(String(128))
    nonce: Mapped[str | None] = mapped_column(String(64))
    intent: Mapped[str] = mapped_column(String(12), nullable=False)
    role: Mapped[str | None] = mapped_column(String(32))
    stage: Mapped[str] = mapped_column(String(16), nullable=False)
    handoff_hash: Mapped[str | None] = mapped_column(String(64), unique=True)
    claims: Mapped[dict | None] = mapped_column(JSON)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True, nullable=False)
