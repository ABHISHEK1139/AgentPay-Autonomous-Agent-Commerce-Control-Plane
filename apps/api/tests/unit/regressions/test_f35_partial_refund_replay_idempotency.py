"""Regression test for Finding F-35.

Validates: Requirements 10.1, Area 7 (Refund Processing).
Issue: Re-delivery of a webhook for a partial refund on a captured payment
calculates cumulative refund balance including the previously saved refund,
causing false balance overflow or duplicate DB insert instead of idempotent replay.
"""

from __future__ import annotations

from datetime import UTC, datetime

from agentpay.adapters.in_memory.payment_repository import (
    InMemoryPaymentRepository,
    InMemoryRefundRepository,
)
from agentpay.adapters.mock.mock_payment_provider import MockPaymentProvider
from agentpay.application.services.reconciliation_service import PaymentReconciler
from agentpay.domain.money import Money
from agentpay.domain.payments import PaymentAttempt, PaymentStatus


def test_f35_partial_refund_webhook_replay_is_idempotent() -> None:
    """F-35: Replaying a partial refund webhook must return idempotent response without raising."""
    payment_repo = InMemoryPaymentRepository()
    refund_repo = InMemoryRefundRepository()
    provider = MockPaymentProvider()
    reconciler = PaymentReconciler(
        payment_provider=provider,
        payment_repo=payment_repo,
        refund_repo=refund_repo,
    )

    tenant_id = "tenant_01"
    attempt_id = "att_f35_01"
    captured_attempt = PaymentAttempt(
        attempt_id=attempt_id,
        intent_id="intent_f35_01",
        tenant_id=tenant_id,
        amount=Money(100_000, "INR"),
        status=PaymentStatus.CAPTURED,
        idempotency_key="idem_f35_01",
        provider="mock",
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )
    payment_repo.save(tenant_id, captured_attempt)

    refund_payload = {
        "attempt_id": attempt_id,
        "refund_id": "rfnd_f35_01",
        "amount_minor": 60_000,
        "currency": "INR",
        "provider": "mock",
    }

    # First delivery: processes partial refund
    res1 = reconciler.reconcile_webhook_event(
        tenant_id=tenant_id,
        event_type="payment.refunded",
        payload=refund_payload,
    )
    assert res1["status"] == "PROCESSED"
    assert res1["payment_status"] == PaymentStatus.PARTIALLY_REFUNDED.value

    # Verify attempt in repo is now PARTIALLY_REFUNDED
    updated_attempt = payment_repo.get(tenant_id, attempt_id)
    assert updated_attempt is not None
    assert updated_attempt.status == PaymentStatus.PARTIALLY_REFUNDED

    # Second delivery (replay): must be idempotent and not raise InvalidPaymentError
    res2 = reconciler.reconcile_webhook_event(
        tenant_id=tenant_id,
        event_type="payment.refunded",
        payload=refund_payload,
    )
    assert res2["status"] == "PROCESSED"
    assert res2.get("is_replay") is True
    assert res2["payment_status"] == PaymentStatus.PARTIALLY_REFUNDED.value
