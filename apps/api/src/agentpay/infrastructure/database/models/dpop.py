"""Relational model for DPoP proof replay tracking (RFC 9449, ADR-0010, ADR-0011)."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, Index, String
from sqlalchemy.orm import Mapped, mapped_column

from agentpay.infrastructure.database.base import Base


class DpopProofJtiModel(Base):
    """Relational model for DPoP single-use proof tracking (RFC 9449 §4.3)."""

    __tablename__ = "dpop_proof_jtis"

    tenant_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    jti_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (Index("ix_dpop_proof_jtis_expires_at", "expires_at"),)
