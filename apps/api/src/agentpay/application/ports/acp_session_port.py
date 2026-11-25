"""Application port for ACP checkout session persistence (§18.2, ADR-0016).

Following Clean Architecture (§8, §10), every method strictly requires
an explicit `tenant_id` partition parameter (§49, §50).
"""

from __future__ import annotations

from typing import Protocol

from agentpay.domain.protocols.acp import AcpCheckoutSession


class AcpCheckoutSessionRepository(Protocol):
    """Port for ACP checkout session persistence and lookup (§18.2, ADR-0016)."""

    def get(self, tenant_id: str, session_id: str) -> AcpCheckoutSession | None:
        """Retrieve an ACP checkout session by session_id within a tenant partition."""
        ...

    def get_by_cart_id(self, tenant_id: str, cart_id: str) -> AcpCheckoutSession | None:
        """Retrieve an ACP checkout session by cart_id within a tenant partition."""
        ...

    def save(self, tenant_id: str, session: AcpCheckoutSession) -> None:
        """Persist or update an ACP checkout session within a tenant partition."""
        ...
