"""Thread-safe, tenant-partitioned in-memory ACP checkout session repository (§18.2, §49, §50)."""

from __future__ import annotations

import threading

from agentpay.application.ports.acp_session_port import AcpCheckoutSessionRepository
from agentpay.domain.errors import CrossTenantAccessError
from agentpay.domain.protocols.acp import AcpCheckoutSession


class InMemoryAcpCheckoutSessionRepository(AcpCheckoutSessionRepository):
    """Thread-safe in-memory store for AcpCheckoutSession entities."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # tenant_id -> session_id -> AcpCheckoutSession
        self._sessions: dict[str, dict[str, AcpCheckoutSession]] = {}

    def get(self, tenant_id: str, session_id: str) -> AcpCheckoutSession | None:
        with self._lock:
            return self._sessions.get(tenant_id, {}).get(session_id)

    def get_by_cart_id(self, tenant_id: str, cart_id: str) -> AcpCheckoutSession | None:
        with self._lock:
            tenant_store = self._sessions.get(tenant_id, {})
            for session in tenant_store.values():
                if session.cart_id == cart_id:
                    return session
            return None

    def save(self, tenant_id: str, session: AcpCheckoutSession) -> None:
        if session.tenant_id != tenant_id:
            raise CrossTenantAccessError(
                f"Session tenant '{session.tenant_id}' does not match context '{tenant_id}'"
            )
        with self._lock:
            tenant_store = self._sessions.setdefault(tenant_id, {})
            tenant_store[session.session_id] = session
