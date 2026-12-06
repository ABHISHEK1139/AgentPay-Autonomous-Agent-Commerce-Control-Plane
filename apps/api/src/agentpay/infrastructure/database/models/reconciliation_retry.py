"""Durable reconciliation scheduler state, not financial state (ADR-0032)."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import Boolean, CheckConstraint, DateTime, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from agentpay.infrastructure.database.base import Base


class ReconciliationRetryModel(Base):
    __tablename__ = "reconciliation_retries"
    __table_args__ = (
        CheckConstraint("attempt_count >= 0", name="ck_reconciliation_retry_non_negative"),
    )

    tenant_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    attempt_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False)
    next_retry_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed: Mapped[bool] = mapped_column(Boolean, nullable=False)
