"""Atomic, tenant-scoped daily spending ledger port (F-40, ADR-0019)."""

from __future__ import annotations

from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import date
from typing import Protocol, runtime_checkable

from agentpay.application.ports.audit_port import AuditLedger
from agentpay.application.ports.commerce_port import CartRepository, InventoryRepository
from agentpay.application.ports.payment_port import (
    IdempotencyStore,
    OrderRepository,
    PaymentRepository,
    ProviderTransactionMappingRepository,
    ProviderWebhookEventRepository,
    RefundRepository,
)


@dataclass(frozen=True, slots=True)
class DailySpendReservation:
    """Identity retained until a payment settles, including the original UTC day."""

    tenant_id: str
    allocation_id: str
    agent_id: str
    utc_day: date
    amount_minor: int
    payment_attempt_id: str | None = None
    cart_id: str | None = None
    released: bool = False


@dataclass(frozen=True, slots=True)
class DailySpendSettlement:
    """Repositories participating in one durable settlement transaction.

    Local ledgers yield None instead and serialize the existing in-memory dependencies.
    """

    ledger: DailySpendLedger
    payment_repo: PaymentRepository
    order_repo: OrderRepository
    inventory_repo: InventoryRepository
    cart_repo: CartRepository
    idempotency_store: IdempotencyStore
    audit_ledger: AuditLedger
    refund_repo: RefundRepository
    # Reads made while the settlement holds the database writer lock must use the same
    # transaction; a second pooled connection can wait on that lock and starve the pool.
    provider_mapping_repo: ProviderTransactionMappingRepository | None = None
    webhook_event_repo: ProviderWebhookEventRepository | None = None


@dataclass(frozen=True, slots=True)
class DailySpendAllocation:
    spent_before_minor: int
    allocated: bool


@runtime_checkable
class DailySpendLedger(Protocol):
    def get_spent_today(self, tenant_id: str, agent_id: str, utc_day: date) -> int:
        """Return cumulative allocated spend for one tenant, agent, and UTC day."""
        ...

    def try_allocate(
        self,
        tenant_id: str,
        agent_id: str,
        utc_day: date,
        amount_minor: int,
        expected_spent_minor: int,
        allocation_id: str | None = None,
    ) -> DailySpendAllocation:
        """Add spend and its optional identity atomically if the balance is unchanged."""
        ...

    def allocate(
        self,
        tenant_id: str,
        agent_id: str,
        utc_day: date,
        amount_minor: int,
        allocation_id: str | None = None,
    ) -> None:
        """Add spend atomically without a prior policy read."""
        ...

    def release(self, tenant_id: str, agent_id: str, utc_day: date, amount_minor: int) -> None:
        """Release anonymous allocated spend without allowing a negative balance."""
        ...

    def get_allocation(self, tenant_id: str, allocation_id: str) -> DailySpendReservation | None:
        """Return a tenant-scoped allocation identity, including released tombstones."""
        ...

    def bind_payment(
        self, tenant_id: str, allocation_id: str, attempt_id: str, cart_id: str | None = None
    ) -> None:
        """Bind an existing allocation to the provider attempt before settlement."""
        ...

    def find_by_payment(self, tenant_id: str, attempt_id: str) -> DailySpendReservation | None:
        """Resolve a provider attempt to its original daily allocation."""
        ...

    def release_allocation(self, tenant_id: str, allocation_id: str) -> bool:
        """Release the original allocation once; return whether it was released now."""
        ...

    def settlement_scope(
        self, tenant_id: str, attempt_id: str
    ) -> AbstractContextManager[DailySpendSettlement | None]:
        """Serialize settlement and atomically commit its database effects, or roll back."""
        ...
