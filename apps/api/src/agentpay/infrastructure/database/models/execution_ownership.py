"""Durable tenant/key execution fence, independent of cached results (ADR-0033)."""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import CheckConstraint, DateTime, Index, String
from sqlalchemy.orm import Mapped, mapped_column

from agentpay.domain.execution_ownership import ExecutionOwnership, ExecutionPhase
from agentpay.infrastructure.database.base import Base


class ExecutionOwnershipModel(Base):
    __tablename__ = "execution_ownership"
    __table_args__ = (
        CheckConstraint(
            "phase IN ('CLAIMED','EFFECTS_STARTED','DISPATCH_STARTED','FINISHED','CANCELLED')",
            name="ck_execution_ownership_phase",
        ),
        Index("ix_execution_ownership_stale", "phase", "updated_at"),
    )

    tenant_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    key: Mapped[str] = mapped_column(String(255), primary_key=True)
    owner_token: Mapped[str] = mapped_column(String(64), nullable=False)
    operation_type: Mapped[str] = mapped_column(String(64), nullable=False)
    request_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    phase: Mapped[str] = mapped_column(String(32), nullable=False)
    cart_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    payment_attempt_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    def to_domain(self) -> ExecutionOwnership:
        return ExecutionOwnership(
            tenant_id=self.tenant_id,
            key=self.key,
            owner_token=self.owner_token,
            operation_type=self.operation_type,
            request_fingerprint=self.request_fingerprint,
            phase=ExecutionPhase(self.phase),
            cart_id=self.cart_id,
            payment_attempt_id=self.payment_attempt_id,
            created_at=self.created_at.replace(tzinfo=UTC)
            if self.created_at.tzinfo is None
            else self.created_at,
            updated_at=self.updated_at.replace(tzinfo=UTC)
            if self.updated_at.tzinfo is None
            else self.updated_at,
        )
