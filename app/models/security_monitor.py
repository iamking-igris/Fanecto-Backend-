"""Short-lived rate reservations and anonymous hourly security counters."""
from sqlalchemy import BigInteger, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column
from app.database.base import Base


class RateBucket(Base):
    __tablename__ = "security_rate_buckets"
    __table_args__ = (Index("ix_security_rate_buckets_window_start", "window_start"),)
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    window_start: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    hits: Mapped[int] = mapped_column(Integer)


class SecurityCounter(Base):
    __tablename__ = "security_counters"
    hour: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    event: Mapped[str] = mapped_column(String(40), primary_key=True)
    count: Mapped[int] = mapped_column(BigInteger)
    last_seen: Mapped[int] = mapped_column(BigInteger)
