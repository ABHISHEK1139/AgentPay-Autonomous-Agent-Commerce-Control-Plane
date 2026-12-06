"""Relational model for durable daily spend allocations (F-40, ADR-0019)."""

from __future__ import annotations

from datetime import date

from sqlalchemy import BigInteger, Boolean, CheckConstraint, Date, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from agentpay.infrastructure.database.base import Base


class DailySpendLedgerModel(Base):
    __tablename__ = "daily_spend_ledger"
    __table_args__ = (CheckConstraint("spent_minor >= 0", name="ck_daily_spend_non_negative"),)

    tenant_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    agent_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    spend_date: Mapped[date] = mapped_column(Date, primary_key=True)
    spent_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)


class DailySpendAllocationModel(Base):
    """Retains allocation identity after release so retries cannot debit another purchase."""

    __tablename__ = "daily_spend_allocations"
    __table_args__ = (
        CheckConstraint("amount_minor >= 0", name="ck_daily_allocation_non_negative"),
        UniqueConstraint("tenant_id", "payment_attempt_id", name="uq_daily_allocation_payment"),
    )

    tenant_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    allocation_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    agent_id: Mapped[str] = mapped_column(String(64), nullable=False)
    spend_date: Mapped[date] = mapped_column(Date, nullable=False)
    amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    payment_attempt_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    cart_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    released: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
