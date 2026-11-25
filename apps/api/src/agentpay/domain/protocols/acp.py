"""Domain model for ACP checkout session state (ADR-0016, design C13)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum


class AcpSessionStatus(StrEnum):
    """Lifecycle status of an ACP checkout session."""

    OPEN = "open"
    COMPLETED = "completed"
    CANCELED = "canceled"
    EXPIRED = "expired"


@dataclass(frozen=True, slots=True)
class AcpCheckoutSession:
    """Canonical domain representation of an ACP checkout session mapped to an AgentPay Cart."""

    tenant_id: str
    session_id: str
    cart_id: str
    status: str
    api_version: str
    created_at: datetime
    updated_at: datetime
    expires_at: datetime

    @property
    def is_open(self) -> bool:
        return self.status == AcpSessionStatus.OPEN.value

    def is_expired(self, now: datetime | None = None) -> bool:
        current_time = now or datetime.now(UTC)
        return self.status == AcpSessionStatus.EXPIRED.value or self.expires_at <= current_time

    def with_status(
        self, new_status: AcpSessionStatus | str, updated_at: datetime | None = None
    ) -> AcpCheckoutSession:
        status_val = (
            new_status.value if isinstance(new_status, AcpSessionStatus) else str(new_status)
        )
        return AcpCheckoutSession(
            tenant_id=self.tenant_id,
            session_id=self.session_id,
            cart_id=self.cart_id,
            status=status_val,
            api_version=self.api_version,
            created_at=self.created_at,
            updated_at=updated_at or datetime.now(UTC),
            expires_at=self.expires_at,
        )
