"""Part B probes for terminal-payment idempotency replay (§42, §43).

A provider-pending checkout writes EXECUTING into its durable result. A later
webhook changes payment/order state, so a replay must observe the terminal state
without another provider create call.
"""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import Mock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from agentpay.adapters.in_memory.commerce_repository import InMemoryCartRepository
from agentpay.adapters.in_memory.payment_repository import (
    InMemoryOrderRepository,
    InMemoryPaymentRepository,
)
from agentpay.adapters.mock.mock_payment_provider import MockPaymentProvider
from agentpay.application.services.reconciliation_service import PaymentReconciler
from agentpay.application.use_cases.purchase_flow import (
    CartCheckoutResult,
    PurchaseExecutionResult,
    PurchaseOrchestrator,
)
from agentpay.domain.action_request import ActionRequest, ActionStatus, Intent, ResourceRef
from agentpay.domain.cart import Cart, CartItem, CartStatus
from agentpay.domain.money import Money
from agentpay.domain.payments import (
    IdempotencyRecord,
    Order,
    OrderStatus,
    PaymentAttempt,
    PaymentStatus,
)
from agentpay.infrastructure.database.base import Base
from agentpay.infrastructure.database.repositories.payment_repository import (
    SqlAlchemyIdempotencyStore,
)


@pytest.mark.parametrize("operation", ["purchase", "cart_checkout"])
@pytest.mark.parametrize("terminal_event", ["payment.captured", "payment.failed"])
def test_pending_result_replay_observes_terminal_webhook(
    operation: str, terminal_event: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    store = SqlAlchemyIdempotencyStore(sessionmaker(bind=engine))
    payment_repo = InMemoryPaymentRepository()
    order_repo = InMemoryOrderRepository()
    cart_repo = InMemoryCartRepository()
    provider = MockPaymentProvider()
    provider_create = Mock(wraps=provider.create_payment)
    monkeypatch.setattr(provider, "create_payment", provider_create)
    amount = Money(100, "USD")
    action = ActionRequest(
        action_id="act_part_b_terminal",
        tenant_id="tenant_a",
        principal_id="buyer_a",
        agent_id="agent_a",
        domain="commerce",
        action="purchase",
        resource=ResourceRef(
            type="cart" if operation == "cart_checkout" else "product", id="resource_a"
        ),
        requested_at=datetime.now(UTC),
        intent=Intent(purpose="terminal replay"),
        amount=amount,
    )
    pending = PaymentAttempt(
        attempt_id="att_part_b_pending",
        intent_id=f"intent_{action.action_id}",
        tenant_id="tenant_a",
        amount=amount,
        status=PaymentStatus.PENDING,
        idempotency_key="idem_part_b_pending",
        provider="mock",
    )
    payment_repo.save("tenant_a", pending)
    order = Order(
        order_id="ord_part_b_pending",
        tenant_id="tenant_a",
        merchant_id="merchant_a",
        buyer_id="buyer_a",
        agent_id="agent_a",
        variant_id="variant_a",
        quantity=1,
        total_amount=amount,
        status=OrderStatus.PENDING_PAYMENT,
        payment_attempt_id=pending.attempt_id,
    )
    order_repo.save("tenant_a", order)
    cart = Cart(
        cart_id="resource_a",
        tenant_id="tenant_a",
        principal_id="buyer_a",
        agent_id="agent_a",
        items=(CartItem(variant_id="variant_a", quantity=1),),
        status=CartStatus.PROCESSING,
    )
    cart_repo.save("tenant_a", cart)
    # Same durable result shape written by both purchase execution paths.
    store.save(
        "tenant_a",
        IdempotencyRecord(
            key=pending.idempotency_key,
            tenant_id="tenant_a",
            operation_type=operation,
            request_hash=action.action_id,
            result_data={
                "action_id": action.action_id,
                "amount_minor": amount.minor_units,
                "currency": amount.currency,
                "payment_id": pending.attempt_id,
                "order_id": order.order_id,
                "order_ids": [order.order_id],
                "cart_id": cart.cart_id,
                "status": "EXECUTING",
                "decision": "ALLOW",
                "request_fingerprint": PurchaseOrchestrator._idempotency_fingerprint(
                    action,
                    operation,
                    variant_id="variant_a" if operation == "purchase" else None,
                    quantity=1 if operation == "purchase" else None,
                    cart_id=cart.cart_id if operation == "cart_checkout" else None,
                ),
            },
        ),
    )
    reconciler = PaymentReconciler(
        payment_provider=provider,
        payment_repo=payment_repo,
        order_repo=order_repo,
    )
    processed = reconciler.reconcile_webhook_event(
        "tenant_a",
        terminal_event,
        {
            "provider": "mock",
            "attempt_id": pending.attempt_id,
            "amount_minor": amount.minor_units,
            "currency": amount.currency,
        },
    )
    assert processed["status"] == "PROCESSED"
    terminal_payment = payment_repo.get("tenant_a", pending.attempt_id)
    assert terminal_payment is not None
    expected_payment = (
        PaymentStatus.CAPTURED if terminal_event == "payment.captured" else PaymentStatus.FAILED
    )
    assert terminal_payment.status is expected_payment
    terminal_order = order_repo.get("tenant_a", order.order_id)
    assert terminal_order is not None
    assert terminal_order.status is (
        OrderStatus.CONFIRMED if terminal_event == "payment.captured" else OrderStatus.CANCELLED
    )
    orchestrator = PurchaseOrchestrator(
        payment_provider=provider,
        payment_repo=payment_repo,
        order_repo=order_repo,
        cart_repo=cart_repo,
        idempotency_store=store,
    )
    replay: PurchaseExecutionResult | CartCheckoutResult
    if operation == "purchase":
        replay = orchestrator.execute_purchase(
            action, "tenant_a", "variant_a", idempotency_key=pending.idempotency_key
        )
    else:
        replay = orchestrator.execute_cart_purchase(
            action, "tenant_a", cart.cart_id, idempotency_key=pending.idempotency_key
        )
    provider_create.assert_not_called()
    assert replay.payment is not None and replay.payment.status is expected_payment
    assert replay.status is (
        ActionStatus.COMPLETED if terminal_event == "payment.captured" else ActionStatus.FAILED
    ), "A terminal payment must not replay EXECUTING forever"
    engine.dispose()
