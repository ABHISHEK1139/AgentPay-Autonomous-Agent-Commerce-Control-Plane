"""Thread-safe, tenant-partitioned in-memory approval repository (§20, §49, §50).

Enforces:
- Explicit multi-tenant data partitioning.
- Strict isolation preventing cross-tenant access.
"""

from __future__ import annotations

import threading
from datetime import UTC, datetime

from agentpay.application.ports.approval_port import ApprovalRepository
from agentpay.domain.approval import (
    Approval,
    ApprovalAlreadyConsumedError,
    ApprovalStatus,
)
from agentpay.domain.errors import (
    ApprovalBindingMismatchError,
    ApprovalConcurrencyError,
    ApprovalExpiredError,
    CrossTenantAccessError,
    InvalidCommerceError,
)


class InMemoryApprovalRepository(ApprovalRepository):
    """Thread-safe in-memory store for Approval records."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # tenant_id -> approval_id -> Approval
        self._approvals: dict[str, dict[str, Approval]] = {}

    def get(self, tenant_id: str, approval_id: str) -> Approval | None:
        with self._lock:
            return self._approvals.get(tenant_id, {}).get(approval_id)

    def save(
        self,
        tenant_id: str,
        approval: Approval,
        *,
        expected_status: ApprovalStatus | None = None,
    ) -> None:
        if approval.tenant_id != tenant_id:
            raise CrossTenantAccessError(
                f"Approval tenant '{approval.tenant_id}' does not match context '{tenant_id}'"
            )
        with self._lock:
            tenant_store = self._approvals.setdefault(tenant_id, {})
            existing = tenant_store.get(approval.approval_id)
            if expected_status is not None and (
                existing is None or existing.status != expected_status
            ):
                raise ApprovalConcurrencyError(
                    f"Approval '{approval.approval_id}' was modified concurrently "
                    f"(expected status '{expected_status.value}', "
                    f"found '{existing.status.value if existing else 'MISSING'}')"
                )
            tenant_store[approval.approval_id] = approval

    def list_for_action(self, tenant_id: str, action_id: str) -> list[Approval]:
        with self._lock:
            tenant_store = self._approvals.get(tenant_id, {})
            return [appr for appr in tenant_store.values() if appr.binding.action_id == action_id]

    def list_pending(self, tenant_id: str) -> list[Approval]:
        """List all pending approval requests strictly within a tenant partition (§49, §50)."""
        with self._lock:
            tenant_store = self._approvals.get(tenant_id, {})
            return [appr for appr in tenant_store.values() if appr.is_pending]

    def list_all_pending_for_maintenance(self) -> list[Approval]:
        """List pending approvals across all partitions strictly for background maintenance (§49)."""
        with self._lock:
            return [
                appr
                for tenant_store in self._approvals.values()
                for appr in tenant_store.values()
                if appr.is_pending
            ]

    def atomic_consume(self, tenant_id: str, approval_id: str) -> Approval:
        """Atomically verify and transition approval to CONSUMED under lock (§20, §177 Vector 10)."""
        with self._lock:
            tenant_store = self._approvals.setdefault(tenant_id, {})
            approval = tenant_store.get(approval_id)
            if approval is None:
                raise InvalidCommerceError(
                    f"Approval '{approval_id}' not found in tenant '{tenant_id}'"
                )
            if approval.status == ApprovalStatus.CONSUMED:
                raise ApprovalAlreadyConsumedError(
                    f"Approval '{approval_id}' has already been consumed"
                )
            if not approval.is_approved:
                raise ApprovalBindingMismatchError(
                    f"Approval is in status '{approval.status.value}', not APPROVED"
                )
            now = datetime.now(UTC)
            if approval.execution_expires_at is None:
                tenant_store[approval_id] = approval.expire(now)
                raise ApprovalExpiredError("Approval has no execution deadline")
            if now >= approval.execution_expires_at:
                tenant_store[approval_id] = approval.expire(now)
                raise ApprovalExpiredError("Approval execution window has expired")
            consumed = approval.consume(now)
            tenant_store[approval_id] = consumed
            return consumed
