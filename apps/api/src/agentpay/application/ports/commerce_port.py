"""Application ports for Commerce: Products, Variants, Inventory, Merchants, and Evidence (§30, §32, §37).

Following Clean Architecture (§8, §10), every method strictly requires
an explicit `tenant_id` partition parameter (§49, §50).
"""

from __future__ import annotations

from datetime import datetime
from typing import Protocol, runtime_checkable

from agentpay.application.ports.payment_port import IdempotencyStore
from agentpay.domain.cart import Cart
from agentpay.domain.commerce import (
    Inventory,
    Merchant,
    Product,
    ProductVariant,
)
from agentpay.domain.evidence import Evidence


@runtime_checkable
class ProductRepository(Protocol):
    """Port for product catalog lookup and persistence."""

    def get(self, tenant_id: str, product_id: str) -> Product | None:
        """Retrieve a product within a tenant partition."""
        ...

    def save(self, tenant_id: str, product: Product) -> None:
        """Persist or update a product within a tenant partition."""
        ...

    def list_by_merchant(self, tenant_id: str, merchant_id: str) -> list[Product]:
        """List products for a merchant within a tenant partition."""
        ...

    def search(self, tenant_id: str, query: str) -> list[Product]:
        """Search products by name or category within a tenant partition."""
        ...


@runtime_checkable
class VariantRepository(Protocol):
    """Port for product variant lookup and persistence."""

    def get(self, tenant_id: str, variant_id: str) -> ProductVariant | None:
        """Retrieve a variant within a tenant partition."""
        ...

    def save(self, tenant_id: str, variant: ProductVariant) -> None:
        """Persist or update a variant within a tenant partition."""
        ...

    def list_by_product(self, tenant_id: str, product_id: str) -> list[ProductVariant]:
        """List all variants for a product within a tenant partition."""
        ...


@runtime_checkable
class InventoryRepository(Protocol):
    """Port for inventory tracking and atomic reservation/release."""

    def get(self, tenant_id: str, variant_id: str) -> Inventory | None:
        """Retrieve inventory for a variant within a tenant partition."""
        ...

    def save(self, tenant_id: str, inventory: Inventory) -> None:
        """Persist or update inventory state within a tenant partition."""
        ...

    def reserve(self, tenant_id: str, variant_id: str, qty: int) -> Inventory:
        """Reserve quantity for a variant, failing closed if insufficient stock."""
        ...

    def release(self, tenant_id: str, variant_id: str, qty: int) -> Inventory:
        """Release previously reserved quantity for a variant."""
        ...

    def release_once(
        self, tenant_id: str, variant_id: str, qty: int, operation_id: str
    ) -> Inventory:
        """Release a reservation for a stable compensation operation identity.

        Adapters without a coordinating database transaction must make duplicate calls
        with the same identity no-ops. Transactional compositions pair the release and
        their durable completion marker in one transaction.
        """
        ...


@runtime_checkable
class MerchantRepository(Protocol):
    """Port for merchant entity persistence and lookup."""

    def get(self, tenant_id: str, merchant_id: str) -> Merchant | None:
        """Retrieve a merchant within a tenant partition."""
        ...

    def save(self, tenant_id: str, merchant: Merchant) -> None:
        """Persist or update a merchant within a tenant partition."""
        ...


@runtime_checkable
class EvidenceRepository(Protocol):
    """Port for evidence provenance persistence and lookup (§32)."""

    def get(self, tenant_id: str, evidence_id: str) -> Evidence | None:
        """Retrieve an evidence record by ID within a tenant partition."""
        ...

    def save(self, tenant_id: str, evidence: Evidence) -> None:
        """Persist an evidence record within a tenant partition."""
        ...

    def list_for_resource(self, tenant_id: str, resource_id: str) -> list[Evidence]:
        """List all evidence recorded for a resource within a tenant partition."""
        ...


@runtime_checkable
class CartRepository(Protocol):
    """Port for shopping cart persistence and lookup (§38, ADR-0006)."""

    def get(self, tenant_id: str, cart_id: str) -> Cart | None:
        """Retrieve a cart by ID within a tenant partition."""
        ...

    def save(self, tenant_id: str, cart: Cart) -> None:
        """Persist or update a cart within a tenant partition."""
        ...

    def list_for_principal(self, tenant_id: str, principal_id: str) -> list[Cart]:
        """List carts owned by a principal within a tenant partition."""
        ...

    def mark_processing(self, tenant_id: str, cart_id: str) -> bool:
        """Conditionally transition cart status from ACTIVE to PROCESSING.

        Returns True if transition succeeded, False if cart is missing or not ACTIVE.
        """
        ...

    def mark_active(
        self, tenant_id: str, cart_id: str, expected_claim_id: str | None = None
    ) -> bool:
        """Release a PROCESSING cart, optionally fencing by the expected claim ID."""
        ...

    def mark_checked_out(self, tenant_id: str, cart_id: str, expected_claim_id: str) -> bool:
        """Complete only the PROCESSING checkout owned by the non-empty claim ID."""
        ...

    def claim_for_checkout(
        self,
        tenant_id: str,
        cart_id: str,
        claim_id: str,
        now: datetime | None = None,
        *,
        execution_key: str | None = None,
        execution_store: IdempotencyStore | None = None,
    ) -> bool:
        """Conditionally claim an ACTIVE cart for checkout exclusively (Req 13.3).

        Updates status to PROCESSING, checkout_claim_id to claim_id, and
        checkout_claimed_at to now.
        Returns True if the claim was acquired, False if the cart was missing,
        already checked out, or claimed concurrently by another checkout.

        Durable handlers must supply both execution arguments. Atomically validate
        tenant/key/owner/cart identity, cart_checkout, CLAIMED and no bound payment
        through the cart update, serialized against execution cancellation/retirement.
        Both repositories must share the same persistence boundary. Supplying only
        one execution argument fails closed. Omitting both is the legacy/non-durable
        mode and provides no execution fence.
        """
        ...
