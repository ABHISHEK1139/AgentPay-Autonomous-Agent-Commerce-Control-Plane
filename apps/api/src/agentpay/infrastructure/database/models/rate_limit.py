"""Relational model for rate limit buckets (§49, ADR-0011)."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import BigInteger, DateTime, String
from sqlalchemy.orm import Mapped, mapped_column

from agentpay.infrastructure.database.base import Base


class RateLimitBucketModel(Base):
    """Relational model for shared token-bucket rate limits (ADR-0011)."""

    __tablename__ = "rate_limit_buckets"

    bucket_key: Mapped[str] = mapped_column(String(255), primary_key=True)
    tokens_milli: Mapped[int] = mapped_column(BigInteger, nullable=False)
    capacity_milli: Mapped[int] = mapped_column(BigInteger, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
