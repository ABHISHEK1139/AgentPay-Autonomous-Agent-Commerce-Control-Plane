"""Pending settlement rolls back atomically and compensation cannot debit another action."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest

from agentpay.api.factory import create_app
from agentpay.domain.action_request import ActionRequest, Intent, ResourceRef
from agentpay.domain.cart import CartStatus
from agentpay.domain.errors import IdempotencyConflictError, IdempotencyInProgressError
from agentpay.domain.execution_ownership import ExecutionPhase
from agentpay.domain.money import Money
from agentpay.domain.payments import Order, OrderStatus, PaymentAttempt, PaymentStatus
from agentpay.infrastructure.database.repositories.daily_spend_repository import (
    SqlAlchemyDailySpendLedger,
)
from agentpay.infrastructure.database.repositories.order_repository import SqlAlchemyOrderRepository
from regressions.test_pending_settlement_lifecycle import (
    AGENT,
    ALLOCATION_TIME,
    NEXT_DAY,
    TENANT,
    PendingProvider,
    _action,
)


@pytest.mark.parametrize("via_poll", [False, True])
def test_pending_failure_transaction_rolls_back_and_restart_can_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, via_poll: bool
) -> None:
    provider = PendingProvider()
    db_url = f"sqlite:///{tmp_path / 'rollback.db'}"
    app = create_app(database_url=db_url, seed_demo_data=True, payment_provider=provider)
    with patch("agentpay.application.use_cases.purchase_flow.datetime") as clock:
        clock.now.return_value = ALLOCATION_TIME
        result = app.orchestrator.execute_purchase(
            _action(), TENANT, "var_01", idempotency_key="idem_pending"
        )
    assert result.payment is not None and result.order is not None
    attempt = result.payment
    provider.authoritative = replace(attempt, status=PaymentStatus.FAILED)
    ledger = app.orchestrator._daily_spend_ledger
    ledger.allocate(TENANT, AGENT, ALLOCATION_TIME.date(), 5000)
    assert app.orchestrator._inventory_repo is not None
    app.orchestrator._inventory_repo.reserve(TENANT, "var_01", 3)
    original_release = SqlAlchemyDailySpendLedger.release_allocation

    def release_then_fail(
        self: SqlAlchemyDailySpendLedger, tenant_id: str, allocation_id: str
    ) -> bool:
        original_release(self, tenant_id, allocation_id)
        raise RuntimeError("Simulated process failure after compensation writes")

    with monkeypatch.context() as failing:
        failing.setattr(SqlAlchemyDailySpendLedger, "release_allocation", release_then_fail)
        with pytest.raises(RuntimeError, match="Simulated process failure"):
            if via_poll:
                app.reconciler.reconcile_unknown_payment(TENANT, attempt.attempt_id)
            else:
                app.reconciler.reconcile_webhook_event(
                    TENANT, "payment.failed", {"provider": "mock", "attempt_id": attempt.attempt_id}
                )
    assert app.orchestrator._payment_repo is not None
    persisted = app.orchestrator._payment_repo.get(TENANT, attempt.attempt_id)
    assert persisted is not None and persisted.status is PaymentStatus.PENDING
    assert app.orchestrator._order_repo is not None
    pending_order = app.orchestrator._order_repo.get(TENANT, result.order.order_id)
    assert pending_order is not None and pending_order.status is OrderStatus.PENDING_PAYMENT
    assert (
        ledger.get_spent_today(TENANT, AGENT, ALLOCATION_TIME.date())
        == attempt.amount.minor_units + 5000
    )
    allocation = ledger.find_by_payment(TENANT, attempt.attempt_id)
    assert allocation is not None and not allocation.released
    inventory = app.orchestrator._inventory_repo.get(TENANT, "var_01")
    assert inventory is not None and inventory.reserved == 4
    restarted = create_app(database_url=db_url, seed_demo_data=False, payment_provider=provider)
    restarted.reconciler.reconcile_unknown_payment(TENANT, attempt.attempt_id)
    restarted.reconciler.reconcile_unknown_payment(TENANT, attempt.attempt_id)
    assert ledger.get_spent_today(TENANT, AGENT, ALLOCATION_TIME.date()) == 5000
    inventory = app.orchestrator._inventory_repo.get(TENANT, "var_01")
    assert inventory is not None and inventory.reserved == 3


@pytest.mark.parametrize("database", [False, True])
def test_pending_nested_payment_response_loss_retains_original_day_allocation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, database: bool
) -> None:
    provider = PendingProvider()
    app = create_app(
        database_url=f"sqlite:///{tmp_path / 'nested.db'}" if database else "",
        seed_demo_data=True,
        payment_provider=provider,
    )
    ledger = app.orchestrator._daily_spend_ledger
    ledger.allocate(TENANT, AGENT, ALLOCATION_TIME.date(), 80000)
    ledger.allocate(TENANT, AGENT, NEXT_DAY.date(), 5000)
    original_create = provider.create_payment
    with patch("agentpay.application.use_cases.purchase_flow.datetime") as clock:
        clock.now.return_value = ALLOCATION_TIME

        def fail_after_midnight(
            tenant_id: str, intent_id: str, amount: Money, idempotency_key: str
        ) -> PaymentAttempt:
            original_create(tenant_id, intent_id, amount, idempotency_key)
            clock.now.return_value = NEXT_DAY
            raise RuntimeError("Provider dependency failed")

        monkeypatch.setattr(provider, "create_payment", fail_after_midnight)
        with pytest.raises(RuntimeError, match="Provider dependency failed"):
            app.orchestrator.execute_purchase(_action(), TENANT, "var_01")
        with pytest.raises(IdempotencyInProgressError):
            app.orchestrator.execute_purchase(_action(), TENANT, "var_01")
    # ADR-0033: lost response leaves a real remote attempt. Retain that action's
    # original-day exposure and leave unrelated allocations on both days untouched.
    assert provider.create_calls == 1
    assert provider.authoritative is not None
    assert ledger.get_spent_today(TENANT, AGENT, ALLOCATION_TIME.date()) == 209900
    assert ledger.get_spent_today(TENANT, AGENT, NEXT_DAY.date()) == 5000
    assert app.orchestrator._idempotency_store is not None
    ownership = app.orchestrator._idempotency_store.get_execution(
        TENANT, f"idem_{_action().action_id}"
    )
    assert ownership is not None and ownership.phase is ExecutionPhase.DISPATCH_STARTED
    assert app.orchestrator._inventory_repo is not None
    inventory = app.orchestrator._inventory_repo.get(TENANT, "var_01")
    assert inventory is not None and inventory.reserved == 1


def test_pending_capture_transaction_rolls_back_all_cart_orders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = PendingProvider()
    db_url = f"sqlite:///{tmp_path / 'capture_rollback.db'}"
    app = create_app(database_url=db_url, seed_demo_data=True, payment_provider=provider)
    orchestrator = app.orchestrator
    cart = orchestrator.create_cart(TENANT, AGENT, "user_01")
    cart = orchestrator.add_cart_item(TENANT, cart.cart_id, "var_01", 1)
    # A second independent order shares the payment; use a direct extra persisted
    # line so the provider-pending total remains under the demo approval threshold.
    action = ActionRequest(
        "act_cart_rollback",
        TENANT,
        "user_01",
        AGENT,
        "commerce",
        "purchase",
        ResourceRef("cart", cart.cart_id),
        ALLOCATION_TIME,
        Intent("capture rollback"),
        amount=Money(129900, "INR"),
    )
    result = orchestrator.execute_cart_purchase(action, TENANT, cart.cart_id)
    assert result.payment is not None
    assert orchestrator._order_repo is not None
    extra = replace(result.orders[0], order_id="ord_second_pending")
    orchestrator._order_repo.save(TENANT, extra)
    provider.authoritative = replace(result.payment, status=PaymentStatus.CAPTURED)
    original_save = SqlAlchemyOrderRepository.save
    count = 0

    def fail_second_save(
        self: SqlAlchemyOrderRepository, tenant_id: str | Order, order: Order | None = None
    ) -> None:
        nonlocal count
        original_save(self, tenant_id, order)
        count += 1
        if count == 2:
            raise RuntimeError("Simulated failure after second confirmation")

    with monkeypatch.context() as failing:
        failing.setattr(SqlAlchemyOrderRepository, "save", fail_second_save)
        with pytest.raises(RuntimeError, match="second confirmation"):
            app.reconciler.reconcile_webhook_event(
                TENANT,
                "payment.captured",
                {
                    "provider": "mock",
                    "attempt_id": result.payment.attempt_id,
                    "currency": "INR",
                    "amount_minor": 129900,
                },
            )
    assert {
        order.status
        for order in orchestrator._order_repo.find_all_by_payment_attempt(
            TENANT, result.payment.attempt_id
        )
    } == {OrderStatus.PENDING_PAYMENT}
    assert orchestrator._cart_repo is not None
    stored_cart = orchestrator._cart_repo.get(TENANT, cart.cart_id)
    assert stored_cart is not None and stored_cart.status is CartStatus.PROCESSING
    restarted = create_app(database_url=db_url, seed_demo_data=False, payment_provider=provider)
    restarted.reconciler.reconcile_unknown_payment(TENANT, result.payment.attempt_id)
    assert {
        order.status
        for order in orchestrator._order_repo.find_all_by_payment_attempt(
            TENANT, result.payment.attempt_id
        )
    } == {OrderStatus.CONFIRMED}
    stored_cart = orchestrator._cart_repo.get(TENANT, cart.cart_id)
    assert stored_cart is not None and stored_cart.status is CartStatus.CHECKED_OUT


@pytest.mark.parametrize("database", [False, True])
def test_bound_daily_spend_allocation_cannot_be_reused_on_another_day(
    tmp_path: Path, database: bool
) -> None:
    app = create_app(
        database_url=f"sqlite:///{tmp_path / 'allocation_identity.db'}" if database else "",
        seed_demo_data=True,
    )
    ledger = app.orchestrator._daily_spend_ledger
    ledger.allocate(TENANT, AGENT, ALLOCATION_TIME.date(), 1000, "same-action")
    ledger.bind_payment(TENANT, "same-action", "original-payment")

    with pytest.raises(IdempotencyConflictError):
        ledger.try_allocate(
            TENANT,
            AGENT,
            NEXT_DAY.date(),
            1000,
            expected_spent_minor=0,
            allocation_id="same-action",
        )
