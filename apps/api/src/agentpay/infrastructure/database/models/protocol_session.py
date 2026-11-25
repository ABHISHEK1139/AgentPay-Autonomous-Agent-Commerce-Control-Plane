"""Relational models for protocol checkout sessions (ADR-0011, ADR-0016)."""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import DateTime, ForeignKey, Index, String
from sqlalchemy.orm import Mapped, mapped_column

from agentpay.domain.protocols.acp import AcpCheckoutSession
from agentpay.infrastructure.database.base import Base


def _ensure_utc(dt: datetime) -> datetime:
    """Normalize naive SQLite DateTime values to timezone-aware UTC (BUG-08)."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


class AcpCheckoutSessionModel(Base):
    """Relational model for ACP checkout session state."""

    __tablename__ = "acp_checkout_sessions"

    tenant_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("tenants.tenant_id", ondelete="CASCADE"), primary_key=True
    )
    session_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    cart_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("carts.cart_id", ondelete="CASCADE"), nullable=False
    )
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    api_version: Mapped[str] = mapped_column(String(32), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        Index("ix_acp_sessions_tenant_cart", "tenant_id", "cart_id"),
        Index("ix_acp_sessions_expires_at", "expires_at"),
    )

    def to_domain(self) -> AcpCheckoutSession:
        return AcpCheckoutSession(
            tenant_id=self.tenant_id,
            session_id=self.session_id,
            cart_id=self.cart_id,
            status=self.status,
            api_version=self.api_version,
            created_at=_ensure_utc(self.created_at),
            updated_at=_ensure_utc(self.updated_at),
            expires_at=_ensure_utc(self.expires_at),
        )

    @classmethod
    def from_domain(cls, session: AcpCheckoutSession) -> AcpCheckoutSessionModel:
        return cls(
            tenant_id=session.tenant_id,
            session_id=session.session_id,
            cart_id=session.cart_id,
            status=session.status,
            api_version=session.api_version,
            created_at=session.created_at,
            updated_at=session.updated_at,
            expires_at=session.expires_at,
        )
