"""Application port for payment webhook verification and ingestion (§61, ADR-0008)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol, runtime_checkable

from agentpay.domain.errors import DomainError
from agentpay.domain.webhooks import ReplayIdentity


class WebhookRejected(DomainError):  # noqa: N818
    """Raised when webhook verification, freshness check, or payload extraction fails."""

    def __init__(
        self,
        http_status: int,
        code: str,
        message: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.http_status = http_status
        self.message = message
        self.details = details or {}


@dataclass(frozen=True, slots=True)
class VerifiedWebhook:
    """Fully verified webhook event container."""

    provider: str
    provider_account_id: str
    replay_identity: ReplayIdentity
    raw_event_type: str
    canonical_event_type: str | None
    provider_payment_id: str | None
    amount_minor: int | None
    currency: str | None
    event_created_at: datetime | None
    delivery_id: str | None
    tenant_hints: tuple[str, ...]
    payload_hash: str
    payload: Mapping[str, Any]


@runtime_checkable
class WebhookVerifier(Protocol):
    """Protocol for provider-specific webhook verifiers."""

    provider: str

    def verify(
        self,
        headers: Mapping[str, str],
        raw_body: bytes,
        now: datetime | None = None,
    ) -> VerifiedWebhook:
        """Verify signature and extract canonical event data. Raises WebhookRejected on failure."""
        ...


@runtime_checkable
class WebhookDedupCache(Protocol):
    """Protocol for bounded in-memory webhook deduplication cache (Req 9.1, 9.2)."""

    def __contains__(self, key: object) -> bool: ...

    def add(self, key: str) -> None: ...

    def __len__(self) -> int: ...

    def clear(self) -> None: ...
