"""Regression test for Finding F-38.

Validates: Requirements 10.1, Area 3 & 4 (Cart Operations & Checkout Orchestration).
Issue: add_cart_item and remove_cart_item lacked cart locking and status checks,
permitting concurrent item mutation during checkout and TOCTOU status overwrite.
"""

from __future__ import annotations

import pytest

from agentpay.adapters.in_memory.commerce_repository import InMemoryCartRepository
from agentpay.application.use_cases.purchase_flow import PurchaseOrchestrator
from agentpay.domain.cart import Cart, CartStatus
from agentpay.domain.errors import InvalidCommerceError


def test_f38_cart_mutation_rejected_when_not_active() -> None:
    """F-38: Adding or removing cart items while cart is PROCESSING must raise InvalidCommerceError."""
    cart_repo = InMemoryCartRepository()
    tenant_id = "tenant_01"
    cart_id = "cart_f38_01"

    cart = Cart(
        cart_id=cart_id,
        tenant_id=tenant_id,
        principal_id="user_01",
        agent_id="agent_01",
        merchant_id="merch_01",
        status=CartStatus.ACTIVE,
    )
    cart_repo.save(tenant_id, cart)

    # Transition cart to PROCESSING (as during checkout)
    assert cart_repo.mark_processing(tenant_id, cart_id) is True

    orch = PurchaseOrchestrator(cart_repo=cart_repo)

    # Attempting to add an item to a PROCESSING cart must fail closed
    with pytest.raises(InvalidCommerceError, match="cart is not ACTIVE"):
        orch.add_cart_item(
            tenant_id=tenant_id,
            cart_id=cart_id,
            variant_id="var_01",
            quantity=1,
        )

    # Attempting to remove an item from a PROCESSING cart must fail closed
    with pytest.raises(InvalidCommerceError, match="cart is not ACTIVE"):
        orch.remove_cart_item(
            tenant_id=tenant_id,
            cart_id=cart_id,
            variant_id="var_01",
        )


def test_f38_cart_repo_save_prevents_overwriting_processing_with_active() -> None:
    """F-38: CartRepository.save must reject saving an ACTIVE cart over a PROCESSING cart."""
    cart_repo = InMemoryCartRepository()
    tenant_id = "tenant_01"
    cart_id = "cart_f38_02"

    cart = Cart(
        cart_id=cart_id,
        tenant_id=tenant_id,
        principal_id="user_01",
        agent_id="agent_01",
        merchant_id="merch_01",
        status=CartStatus.ACTIVE,
    )
    cart_repo.save(tenant_id, cart)

    # Mark PROCESSING
    assert cart_repo.mark_processing(tenant_id, cart_id) is True

    # Attempting to overwrite existing PROCESSING cart with ACTIVE cart domain object must raise
    stale_active_cart = Cart(
        cart_id=cart_id,
        tenant_id=tenant_id,
        principal_id="user_01",
        agent_id="agent_01",
        merchant_id="merch_01",
        status=CartStatus.ACTIVE,
    )
    with pytest.raises(InvalidCommerceError, match="Cannot overwrite cart"):
        cart_repo.save(tenant_id, stale_active_cart)
