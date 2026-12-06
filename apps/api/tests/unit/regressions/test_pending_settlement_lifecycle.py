"""F-40/F-49: pending payments retain and durably settle their original allocations."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

import pytest

from agentpay.adapters.in_memory.payment_repository import (
    InMemoryOrderRepository,
    InMemoryPaymentRepository,
)
from agentpay.adapters.mock.mock_payment_provider import MockPaymentProvider
from agentpay.api.factory import create_app
from agentpay.application.services.reconciliation_service import PaymentReconciler
from agentpay.application.use_cases.purchase_flow import CartCheckoutResult, PurchaseExecutionResult
from agentpay.domain.action_request import ActionRequest, ActionStatus, Intent, ResourceRef
from agentpay.domain.cart import CartStatus
from agentpay.domain.commerce import ProductVariant
from agentpay.domain.errors import InvalidPaymentError
from agentpay.domain.money import Money
from agentpay.domain.payments import Order, OrderStatus, PaymentAttempt, PaymentStatus

TENANT = "tenant_01"
AGENT = "agent_01"
ALLOCATION_TIME = datetime(2026, 12, 1, 23, 59, 58, tzinfo=UTC)
NEXT_DAY = ALLOCATION_TIME + timedelta(days=1)


class PendingProvider(MockPaymentProvider):
    def __init__(self, initial: PaymentStatus = PaymentStatus.PENDING) -> None:
        super().__init__()
        self.initial = initial
        self.authoritative: PaymentAttempt | None = None
        self.create_calls = 0
        self.get_calls = 0
        self.query_barrier: Barrier | None = None

    def create_payment(
        self, tenant_id: str, intent_id: str, amount: Money, idempotency_key: str
    ) -> PaymentAttempt:
        self.create_calls += 1
        attempt = replace(
            super().create_payment(tenant_id, intent_id, amount, idempotency_key),
            status=self.initial,
            created_at=ALLOCATION_TIME,
            failure_reason=None,
        )
        self.authoritative = attempt
        return attempt

    def get_payment(self, tenant_id: str, attempt_id: str) -> PaymentAttempt:
        self.get_calls += 1
        if self.query_barrier is not None:
            self.query_barrier.wait(timeout=10)
        assert self.authoritative is not None
        return self.authoritative

    def reconcile_timeout(self, tenant_id: str, attempt_id: str) -> PaymentAttempt:
        return self.get_payment(tenant_id, attempt_id)


def test_authorized_pending_payment_settles_linked_order() -> None:
    """Verified authorization must not leave an already authorized order pending forever."""
    provider = PendingProvider(PaymentStatus.AUTHORIZED)
    payment_repo = InMemoryPaymentRepository()
    order_repo = InMemoryOrderRepository()
    stored = PaymentAttempt(
        "pay_authorized",
        "intent_authorized",
        TENANT,
        Money(1000, "INR"),
        PaymentStatus.PENDING,
        "idem_authorized",
        "mock",
    )
    payment_repo.save(TENANT, stored)
    order_repo.save(
        TENANT,
        Order(
            order_id="order_authorized",
            tenant_id=TENANT,
            merchant_id="merchant_01",
            buyer_id="user_01",
            agent_id=AGENT,
            variant_id="var_01",
            quantity=1,
            total_amount=stored.amount,
            payment_attempt_id=stored.attempt_id,
        ),
    )
    provider.authoritative = replace(stored, status=PaymentStatus.AUTHORIZED)
    reconciler = PaymentReconciler(provider, payment_repo, order_repo=order_repo)

    reconciler.reconcile_unknown_payment(TENANT, stored.attempt_id)

    settled = order_repo.get(TENANT, "order_authorized")
    assert settled is not None
    assert settled.status is OrderStatus.CONFIRMED


def _action(resource_id: str = "prod_01", cart: bool = False) -> ActionRequest:
    return ActionRequest(
        action_id="act_pending_cart" if cart else "act_pending_single",
        tenant_id=TENANT,
        principal_id="user_01",
        agent_id=AGENT,
        domain="commerce",
        action="purchase",
        resource=ResourceRef(type="cart" if cart else "product", id=resource_id),
        requested_at=ALLOCATION_TIME,
        intent=Intent(purpose="Verify durable asynchronous settlement"),
        amount=Money(130000 if cart else 129900, "INR"),
    )


@pytest.mark.parametrize(
    "initial", [PaymentStatus.CREATED, PaymentStatus.PENDING, PaymentStatus.UNKNOWN]
)
@pytest.mark.parametrize("cart", [False, True])
@pytest.mark.parametrize("via_poll", [False, True])
@pytest.mark.parametrize("terminal", [PaymentStatus.CAPTURED, PaymentStatus.FAILED])
def test_pending_settlement_survives_restart_and_midnight(
    tmp_path: Path,
    initial: PaymentStatus,
    cart: bool,
    via_poll: bool,
    terminal: PaymentStatus,
) -> None:
    provider = PendingProvider(initial)
    db_url = f"sqlite:///{tmp_path / 'pending.db'}"
    app = create_app(database_url=db_url, seed_demo_data=True, payment_provider=provider)
    orchestrator = app.orchestrator
    cart_id: str | None = None
    result: CartCheckoutResult | PurchaseExecutionResult
    if cart:
        assert orchestrator._variant_repo is not None
        orchestrator._variant_repo.save(
            TENANT,
            ProductVariant(
                "var_pending_02", "prod_01", "SKU-PENDING-02", "Second line", Money(100, "INR")
            ),
        )
        assert orchestrator._inventory_repo is not None
        from agentpay.domain.commerce import Inventory

        orchestrator._inventory_repo.save(TENANT, Inventory("var_pending_02", TENANT, 10))
        with (
            patch("agentpay.application.use_cases.purchase_flow.datetime") as clock,
            patch("agentpay.domain.cart.datetime") as cart_clock,
        ):
            clock.now.return_value = ALLOCATION_TIME
            cart_clock.now.return_value = ALLOCATION_TIME
            basket = orchestrator.create_cart(TENANT, AGENT, "user_01")
            basket = orchestrator.add_cart_item(TENANT, basket.cart_id, "var_01", 1)
            basket = orchestrator.add_cart_item(TENANT, basket.cart_id, "var_pending_02", 1)
            cart_id = basket.cart_id
            action = _action(cart_id, cart=True)
            result = orchestrator.execute_cart_purchase(
                action, TENANT, cart_id, idempotency_key="idem_pending"
            )
    else:
        action = _action()
        with patch("agentpay.application.use_cases.purchase_flow.datetime") as clock:
            clock.now.return_value = ALLOCATION_TIME
            result = orchestrator.execute_purchase(
                action, TENANT, "var_01", idempotency_key="idem_pending"
            )
    assert result.status is (
        ActionStatus.FAILED if initial is PaymentStatus.UNKNOWN else ActionStatus.EXECUTING
    )
    if initial is PaymentStatus.UNKNOWN:
        assert result.rejection_reason == "Payment gateway timeout; pending reconciliation"
    assert result.payment is not None
    attempt = result.payment
    assert orchestrator._inventory_repo is not None
    orchestrator._inventory_repo.reserve(TENANT, "var_01", 3)  # another payment's reservation
    ledger = orchestrator._daily_spend_ledger
    ledger.allocate(TENANT, AGENT, ALLOCATION_TIME.date(), 5000)
    ledger.allocate(TENANT, AGENT, NEXT_DAY.date(), 7000)
    provider.authoritative = replace(attempt, status=terminal, updated_at=NEXT_DAY)

    restarted = create_app(database_url=db_url, seed_demo_data=False, payment_provider=provider)
    for _ in range(2):
        with patch("agentpay.application.services.reconciliation_service.datetime") as clock:
            clock.now.return_value = NEXT_DAY
            if via_poll:
                settled = restarted.reconciler.reconcile_unknown_payment(TENANT, attempt.attempt_id)
                assert settled.status is terminal
            else:
                response = restarted.reconciler.reconcile_webhook_event(
                    TENANT,
                    "payment.captured" if terminal is PaymentStatus.CAPTURED else "payment.failed",
                    {
                        "provider": "mock",
                        "attempt_id": attempt.attempt_id,
                        "amount_minor": attempt.amount.minor_units,
                        "currency": "INR",
                    },
                )
                assert response["payment_status"] == terminal.value

    ledger = restarted.orchestrator._daily_spend_ledger
    expected_spend = 5000 + (
        attempt.amount.minor_units if terminal is PaymentStatus.CAPTURED else 0
    )
    assert ledger.get_spent_today(TENANT, AGENT, ALLOCATION_TIME.date()) == expected_spend
    assert ledger.get_spent_today(TENANT, AGENT, NEXT_DAY.date()) == 7000
    assert restarted.orchestrator._order_repo is not None
    orders = restarted.orchestrator._order_repo.find_all_by_payment_attempt(
        TENANT, attempt.attempt_id
    )
    assert len(orders) == (2 if cart else 1)
    assert {order.status.value for order in orders} == (
        {"CONFIRMED"} if terminal is PaymentStatus.CAPTURED else {"CANCELLED"}
    )
    assert restarted.orchestrator._inventory_repo is not None
    inventory = restarted.orchestrator._inventory_repo.get(TENANT, "var_01")
    assert inventory is not None
    assert inventory.reserved == (4 if terminal is PaymentStatus.CAPTURED else 3)
    if cart_id is not None:
        assert restarted.orchestrator._cart_repo is not None
        settled_cart = restarted.orchestrator._cart_repo.get(TENANT, cart_id)
        assert settled_cart is not None
        assert settled_cart.status is (
            CartStatus.CHECKED_OUT if terminal is PaymentStatus.CAPTURED else CartStatus.ACTIVE
        )
    with patch("agentpay.application.use_cases.purchase_flow.datetime") as clock:
        clock.now.return_value = NEXT_DAY
        replay = (
            restarted.orchestrator.execute_cart_purchase(
                action, TENANT, cart_id, idempotency_key="idem_pending"
            )
            if cart_id is not None
            else restarted.orchestrator.execute_purchase(
                action, TENANT, "var_01", idempotency_key="idem_pending"
            )
        )
    assert replay.status is (
        ActionStatus.COMPLETED if terminal is PaymentStatus.CAPTURED else ActionStatus.FAILED
    )
    assert provider.create_calls == 1


@pytest.mark.parametrize("mismatch", ["amount", "currency", "intent", "idempotency", "provider"])
def test_pending_poll_rejects_changed_monetary_identity(mismatch: str) -> None:
    from agentpay.adapters.in_memory.payment_repository import InMemoryPaymentRepository

    stored = PaymentAttempt(
        "pay_bound",
        "intent_bound",
        TENANT,
        Money(100, "USD"),
        PaymentStatus.UNKNOWN,
        "idem_bound",
        "mock",
    )
    provider = PendingProvider()
    captured = replace(stored, status=PaymentStatus.CAPTURED)
    provider.authoritative = {
        "amount": replace(captured, amount=Money(101, "USD")),
        "currency": replace(captured, amount=Money(100, "EUR")),
        "intent": replace(captured, intent_id="intent_other"),
        "idempotency": replace(captured, idempotency_key="idem_other"),
        "provider": replace(captured, provider="other"),
    }[mismatch]
    # This provider intentionally has no timeout-only helper; polling must validate the result.
    repo = InMemoryPaymentRepository()
    repo.save(TENANT, stored)
    reconciler = PaymentReconciler(provider, repo)
    with patch.object(provider, "reconcile_timeout", None), pytest.raises(InvalidPaymentError):
        reconciler.reconcile_unknown_payment(TENANT, stored.attempt_id)
    assert repo.get(TENANT, stored.attempt_id) == stored


def test_pending_failure_concurrent_webhook_and_poll_release_once(tmp_path: Path) -> None:
    provider = PendingProvider()
    db_url = f"sqlite:///{tmp_path / 'pending_concurrent.db'}"
    app = create_app(database_url=db_url, seed_demo_data=True, payment_provider=provider)
    with patch("agentpay.application.use_cases.purchase_flow.datetime") as clock:
        clock.now.return_value = ALLOCATION_TIME
        result = app.orchestrator.execute_purchase(
            _action(), TENANT, "var_01", idempotency_key="idem_race"
        )
    assert result.payment is not None
    attempt = result.payment
    provider.authoritative = replace(attempt, status=PaymentStatus.FAILED)
    assert app.orchestrator._inventory_repo is not None
    app.orchestrator._inventory_repo.reserve(TENANT, "var_01", 10)
    app.orchestrator._daily_spend_ledger.allocate(TENANT, AGENT, ALLOCATION_TIME.date(), 5000)
    replicas = [
        create_app(database_url=db_url, seed_demo_data=False, payment_provider=provider)
        for _ in range(8)
    ]
    barrier = Barrier(8)

    def settle(index: int) -> None:
        barrier.wait(timeout=10)
        if index % 2:
            replicas[index].reconciler.reconcile_unknown_payment(TENANT, attempt.attempt_id)
        else:
            replicas[index].reconciler.reconcile_webhook_event(
                TENANT, "payment.failed", {"provider": "mock", "attempt_id": attempt.attempt_id}
            )

    with ThreadPoolExecutor(max_workers=8) as executor:
        list(executor.map(settle, range(8)))
    assert (
        app.orchestrator._daily_spend_ledger.get_spent_today(TENANT, AGENT, ALLOCATION_TIME.date())
        == 5000
    )
    inventory = app.orchestrator._inventory_repo.get(TENANT, "var_01")
    assert inventory is not None and inventory.reserved == 10
