"""Razorpay polling must bind returned evidence to the queried provider order."""

from __future__ import annotations

import json
from typing import Any

import pytest

from agentpay.adapters.in_memory.payment_repository import InMemoryPaymentRepository
from agentpay.adapters.razorpay_sandbox_provider import RazorpaySandboxProvider
from agentpay.application.services.reconciliation_service import PaymentReconciler
from agentpay.domain.errors import InvalidPaymentError
from agentpay.domain.money import Money
from agentpay.domain.payments import PaymentAttempt, PaymentStatus


@pytest.mark.parametrize("response_id", [None, 17, "order_different_identity"])
def test_razorpay_polling_rejects_missing_or_mismatched_order_id(response_id: Any) -> None:
    tenant_id = "tenant_provider_identity"
    attempt = PaymentAttempt(
        attempt_id="pay_internal_provider_identity",
        intent_id="intent_provider_identity",
        tenant_id=tenant_id,
        amount=Money(5000, "USD"),
        status=PaymentStatus.CREATED,
        idempotency_key="idem_provider_identity",
        provider="razorpay",
        provider_payment_id="order_expected_identity",
    )
    repo = InMemoryPaymentRepository()
    repo.save(tenant_id, attempt)

    def transport(request: Any) -> tuple[int, bytes, dict[str, str]]:
        assert request.full_url.endswith("/orders/order_expected_identity")
        return (
            200,
            json.dumps(
                {
                    "id": response_id,
                    "status": "paid",
                    "amount": 5000,
                    "currency": "USD",
                    "notes": {
                        "tenant_id": tenant_id,
                        "intent_id": attempt.intent_id,
                        "idempotency_key": attempt.idempotency_key,
                    },
                }
            ).encode(),
            {},
        )

    provider = RazorpaySandboxProvider(
        key_id="rzp_test_real12345",
        key_secret="sec_real_secret_123456",
        transport=transport,
    )

    with pytest.raises(InvalidPaymentError, match=r"provider.*ID|ID.*provider"):
        PaymentReconciler(provider, repo).reconcile_unknown_payment(tenant_id, attempt.attempt_id)

    unchanged = repo.get(tenant_id, attempt.attempt_id)
    assert unchanged == attempt
