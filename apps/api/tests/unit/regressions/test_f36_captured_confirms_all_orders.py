"""Regression test for Finding F-36.

Validates: Requirements 10.1, Area 6 (Reconciliation).
Issue: Webhook payment.captured reconciler only confirmed the first order (orders[0])
in multi-order checkouts, leaving remaining orders stuck in PENDING_PAYMENT.
"""

from __future__ import annotations

from datetime import UTC, datetime

from agentpay.adapters.in_memory.payment_repository import (
    InMemoryOrderRepository,
    InMemoryPaymentRepository,
)
from agentpay.adapters.mock.mock_payment_provider import MockPaymentProvider
from agentpay.application.services.reconciliation_service import PaymentReconciler
from agentpay.domain.money import Money
from agentpay.domain.payments import Order, OrderStatus, PaymentAttempt, PaymentStatus


def test_f36_webhook_payment_captured_confirms_all_orders() -> None:
    """F-36: Webhook payment.captured must transition all associated orders to CONFIRMED."""
    payment_repo = InMemoryPaymentRepository()
    order_repo = InMemoryOrderRepository()
    provider = MockPaymentProvider()
    reconciler = PaymentReconciler(
        payment_provider=provider,
        payment_repo=payment_repo,
        order_repo=order_repo,
    )

    tenant_id = "tenant_01"
    attempt_id = "att_f36_01"
    authorized_attempt = PaymentAttempt(
        attempt_id=attempt_id,
        intent_id="intent_f36_01",
        tenant_id=tenant_id,
        amount=Money(200_000, "INR"),
        status=PaymentStatus.AUTHORIZED,
        idempotency_key="idem_f36_01",
        provider="mock",
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )
    payment_repo.save(tenant_id, authorized_attempt)

    # Seed 3 orders associated with this payment attempt
    for i in (1, 2, 3):
        order = Order(
            order_id=f"ord_f36_{i}",
            tenant_id=tenant_id,
            merchant_id="merch_01",
            buyer_id="buyer_01",
            agent_id="agent_01",
            variant_id=f"var_0{i}",
            quantity=1,
            total_amount=Money(66_000, "INR"),
            status=OrderStatus.PENDING_PAYMENT,
            payment_attempt_id=attempt_id,
        )
        order_repo.save(tenant_id, order)

    # Reconcile payment.captured webhook
    res = reconciler.reconcile_webhook_event(
        tenant_id=tenant_id,
        event_type="payment.captured",
        payload={
            "attempt_id": attempt_id,
            "provider": "mock",
            "currency": "INR",
            "amount_minor": 200_000,
        },
    )
    assert res["status"] == "PROCESSED"
    assert res["payment_status"] == PaymentStatus.CAPTURED.value

    # Verify ALL 3 orders were transitioned to CONFIRMED
    for i in (1, 2, 3):
        ord_saved = order_repo.get(tenant_id, f"ord_f36_{i}")
        assert ord_saved is not None, f"Order ord_f36_{i} not found"
        assert ord_saved.status == OrderStatus.CONFIRMED, (
            f"Order ord_f36_{i} has status {ord_saved.status}, expected CONFIRMED"
        )
