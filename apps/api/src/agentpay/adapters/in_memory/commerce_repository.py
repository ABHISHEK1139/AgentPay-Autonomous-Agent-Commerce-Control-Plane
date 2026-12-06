"""Thread-safe, tenant-partitioned in-memory commerce repositories (§30, §32, §49, §50).

Implements repositories for Products, Variants, Inventory, Merchants, and Evidence.
All methods strictly enforce the tenant boundary.
"""

from __future__ import annotations

import threading
from datetime import UTC, datetime

from agentpay.adapters.in_memory.identity_repository import format_tenant_cache_key
from agentpay.adapters.in_memory.payment_repository import InMemoryIdempotencyStore
from agentpay.application.ports.commerce_port import (
    CartRepository,
    EvidenceRepository,
    InventoryRepository,
    MerchantRepository,
    ProductRepository,
    VariantRepository,
)
from agentpay.application.ports.payment_port import IdempotencyStore
from agentpay.domain.cart import Cart, CartStatus
from agentpay.domain.commerce import (
    Inventory,
    Merchant,
    Product,
    ProductVariant,
)
from agentpay.domain.errors import (
    CrossTenantAccessError,
    InsufficientInventoryError,
    InvalidCommerceError,
)
from agentpay.domain.evidence import Evidence


class InMemoryProductRepository(ProductRepository):
    """Thread-safe in-memory store for Products."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # storage key: format_tenant_cache_key(tenant_id, "product", product_id)
        self._products: dict[str, Product] = {}

    def get(self, tenant_id: str, product_id: str) -> Product | None:
        key = format_tenant_cache_key(tenant_id, "product", product_id)
        with self._lock:
            return self._products.get(key)

    def save(self, tenant_id: str, product: Product) -> None:
        if product.tenant_id != tenant_id:
            raise CrossTenantAccessError(
                f"Product tenant '{product.tenant_id}' does not match repository context '{tenant_id}'"
            )
        key = format_tenant_cache_key(tenant_id, "product", product.product_id)
        with self._lock:
            self._products[key] = product

    def list_by_merchant(self, tenant_id: str, merchant_id: str) -> list[Product]:
        prefix = f"tenant:{tenant_id}:product:"
        with self._lock:
            return [
                p
                for k, p in self._products.items()
                if k.startswith(prefix) and p.merchant_id == merchant_id
            ]

    def search(self, tenant_id: str, query: str) -> list[Product]:
        q = query.strip().lower()
        prefix = f"tenant:{tenant_id}:product:"
        with self._lock:
            return [
                p
                for k, p in self._products.items()
                if k.startswith(prefix) and (q in p.name.lower() or q in p.category.lower())
            ]


class InMemoryVariantRepository(VariantRepository):
    """Thread-safe in-memory store for ProductVariants."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # tenant_id -> variant_id -> ProductVariant
        self._variants: dict[str, dict[str, ProductVariant]] = {}

    def get(self, tenant_id: str, variant_id: str) -> ProductVariant | None:
        with self._lock:
            return self._variants.get(tenant_id, {}).get(variant_id)

    def save(self, tenant_id: str, variant: ProductVariant) -> None:
        with self._lock:
            tenant_store = self._variants.setdefault(tenant_id, {})
            tenant_store[variant.variant_id] = variant

    def list_by_product(self, tenant_id: str, product_id: str) -> list[ProductVariant]:
        with self._lock:
            tenant_store = self._variants.get(tenant_id, {})
            return [v for v in tenant_store.values() if v.product_id == product_id]


class InMemoryInventoryRepository(InventoryRepository):
    """Thread-safe in-memory store for Inventory with atomic reserve/release."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # storage key: format_tenant_cache_key(tenant_id, "inventory", variant_id)
        self._inventory: dict[str, Inventory] = {}
        self._release_operations: dict[tuple[str, str], tuple[str, int]] = {}

    def get(self, tenant_id: str, variant_id: str) -> Inventory | None:
        key = format_tenant_cache_key(tenant_id, "inventory", variant_id)
        with self._lock:
            return self._inventory.get(key)

    def save(self, tenant_id: str, inventory: Inventory) -> None:
        if inventory.tenant_id != tenant_id:
            raise CrossTenantAccessError(
                f"Inventory tenant '{inventory.tenant_id}' does not match context '{tenant_id}'"
            )
        key = format_tenant_cache_key(tenant_id, "inventory", inventory.variant_id)
        with self._lock:
            self._inventory[key] = inventory

    def reserve(self, tenant_id: str, variant_id: str, qty: int) -> Inventory:
        key = format_tenant_cache_key(tenant_id, "inventory", variant_id)
        with self._lock:
            current = self._inventory.get(key)
            if current is None:
                raise InsufficientInventoryError(
                    f"No inventory record found for variant '{variant_id}' in tenant '{tenant_id}'"
                )
            updated = current.reserve(qty)
            self._inventory[key] = updated
            return updated

    def release(self, tenant_id: str, variant_id: str, qty: int) -> Inventory:
        key = format_tenant_cache_key(tenant_id, "inventory", variant_id)
        with self._lock:
            current = self._inventory.get(key)
            if current is None:
                raise InvalidCommerceError(
                    f"No inventory record found for variant '{variant_id}' in tenant '{tenant_id}'"
                )
            updated = current.release(qty)
            self._inventory[key] = updated
            return updated

    def release_once(
        self, tenant_id: str, variant_id: str, qty: int, operation_id: str
    ) -> Inventory:
        if not operation_id.strip():
            raise InvalidCommerceError("Inventory release operation_id must not be empty")
        qty_obj: object = qty
        if isinstance(qty_obj, bool) or not isinstance(qty_obj, int) or qty_obj <= 0:
            raise InvalidCommerceError("Inventory release qty must be a positive integer")
        operation_key = (tenant_id, operation_id)
        requested = (variant_id, qty)
        with self._lock:
            completed = self._release_operations.get(operation_key)
            if completed is not None:
                if completed != requested:
                    raise InvalidCommerceError(
                        "Inventory release operation_id was reused with different arguments"
                    )
                inventory_key = format_tenant_cache_key(tenant_id, "inventory", variant_id)
                current = self._inventory.get(inventory_key)
                if current is None:
                    raise InvalidCommerceError(
                        f"No inventory record found for variant '{variant_id}' in tenant '{tenant_id}'"
                    )
                return current

            inventory_key = format_tenant_cache_key(tenant_id, "inventory", variant_id)
            current = self._inventory.get(inventory_key)
            if current is None:
                raise InvalidCommerceError(
                    f"No inventory record found for variant '{variant_id}' in tenant '{tenant_id}'"
                )
            updated = current.release(qty)
            self._inventory[inventory_key] = updated
            self._release_operations[operation_key] = requested
            return updated


class InMemoryMerchantRepository(MerchantRepository):
    """Thread-safe in-memory store for Merchants."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._merchants: dict[str, Merchant] = {}

    def get(self, tenant_id: str, merchant_id: str) -> Merchant | None:
        key = format_tenant_cache_key(tenant_id, "merchant", merchant_id)
        with self._lock:
            return self._merchants.get(key)

    def save(self, tenant_id: str, merchant: Merchant) -> None:
        if merchant.tenant_id != tenant_id:
            raise CrossTenantAccessError(
                f"Merchant tenant '{merchant.tenant_id}' does not match context '{tenant_id}'"
            )
        key = format_tenant_cache_key(tenant_id, "merchant", merchant.merchant_id)
        with self._lock:
            self._merchants[key] = merchant


class InMemoryEvidenceRepository(EvidenceRepository):
    """Thread-safe in-memory store for Evidence records."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # tenant_id -> evidence_id -> Evidence
        self._evidence: dict[str, dict[str, Evidence]] = {}

    def get(self, tenant_id: str, evidence_id: str) -> Evidence | None:
        with self._lock:
            return self._evidence.get(tenant_id, {}).get(evidence_id)

    def save(self, tenant_id: str, evidence: Evidence) -> None:
        if evidence.tenant_id != tenant_id:
            raise CrossTenantAccessError(
                f"Evidence tenant '{evidence.tenant_id}' does not match context '{tenant_id}'"
            )
        with self._lock:
            tenant_store = self._evidence.setdefault(tenant_id, {})
            tenant_store[evidence.evidence_id] = evidence

    def list_for_resource(self, tenant_id: str, resource_id: str) -> list[Evidence]:
        with self._lock:
            tenant_store = self._evidence.get(tenant_id, {})
            return [e for e in tenant_store.values() if e.resource_id == resource_id]


class InMemoryCartRepository(CartRepository):
    """Thread-safe in-memory store for shopping carts (ADR-0006)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._checkout_execution_store: InMemoryIdempotencyStore | None = None
        # tenant_id -> cart_id -> Cart
        self._carts: dict[str, dict[str, Cart]] = {}

    def get(self, tenant_id: str, cart_id: str) -> Cart | None:
        with self._lock:
            return self._carts.get(tenant_id, {}).get(cart_id)

    def save(self, tenant_id: str, cart: Cart) -> None:
        if cart.tenant_id != tenant_id:
            raise CrossTenantAccessError(
                f"Cart tenant '{cart.tenant_id}' does not match repository context '{tenant_id}'"
            )
        with self._lock:
            tenant_store = self._carts.setdefault(tenant_id, {})
            existing = tenant_store.get(cart.cart_id)
            if (
                existing is not None
                and existing.status in (CartStatus.PROCESSING, CartStatus.CHECKED_OUT)
                and cart.status == CartStatus.ACTIVE
            ):
                raise InvalidCommerceError(
                    f"Cannot overwrite cart '{cart.cart_id}' in state '{existing.status.value}' with ACTIVE state"
                )
            tenant_store[cart.cart_id] = cart

    def list_for_principal(self, tenant_id: str, principal_id: str) -> list[Cart]:
        with self._lock:
            tenant_store = self._carts.get(tenant_id, {})
            return [c for c in tenant_store.values() if c.principal_id == principal_id]

    def mark_processing(self, tenant_id: str, cart_id: str) -> bool:
        with self._lock:
            cart = self._carts.get(tenant_id, {}).get(cart_id)
            if cart is None or cart.status is not CartStatus.ACTIVE:
                return False
            self._carts[tenant_id][cart_id] = cart.mark_processing()
            return True

    def mark_active(
        self, tenant_id: str, cart_id: str, expected_claim_id: str | None = None
    ) -> bool:
        with self._lock:
            cart = self._carts.get(tenant_id, {}).get(cart_id)
            if (
                cart is None
                or cart.status is not CartStatus.PROCESSING
                or (expected_claim_id is not None and cart.checkout_claim_id != expected_claim_id)
            ):
                return False
            self._carts[tenant_id][cart_id] = cart.mark_active()
            return True

    def mark_checked_out(self, tenant_id: str, cart_id: str, expected_claim_id: str) -> bool:
        if not expected_claim_id or not expected_claim_id.strip():
            return False
        with self._lock:
            cart = self._carts.get(tenant_id, {}).get(cart_id)
            if (
                cart is None
                or cart.status is not CartStatus.PROCESSING
                or cart.checkout_claim_id != expected_claim_id
            ):
                return False
            self._carts[tenant_id][cart_id] = cart.mark_checked_out()
            return True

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
        if execution_key is None and execution_store is None:
            return self._claim_for_checkout(tenant_id, cart_id, claim_id, now)
        if execution_key is None or not isinstance(execution_store, InMemoryIdempotencyStore):
            return False
        # Cancellation uses the same execution lock. Keep execution -> cart lock
        # ordering so validation and the cart mutation form one atomic operation.
        with execution_store.guard_cart_claim(
            tenant_id, execution_key, claim_id, cart_id
        ) as allowed:
            if not allowed:
                return False
            return self._claim_for_checkout(
                tenant_id, cart_id, claim_id, now, execution_store=execution_store
            )

    def _claim_for_checkout(
        self,
        tenant_id: str,
        cart_id: str,
        claim_id: str,
        now: datetime | None,
        *,
        execution_store: InMemoryIdempotencyStore | None = None,
    ) -> bool:
        with self._lock:
            if execution_store is not None:
                if (
                    self._checkout_execution_store is not None
                    and self._checkout_execution_store is not execution_store
                ):
                    return False
                self._checkout_execution_store = execution_store
            cart = self._carts.get(tenant_id, {}).get(cart_id)
            if cart is None or cart.status is not CartStatus.ACTIVE:
                return False
            now_dt = now or datetime.now(UTC)
            self._carts[tenant_id][cart_id] = cart.mark_processing(
                claim_id=claim_id, claimed_at=now_dt
            )
            return True
