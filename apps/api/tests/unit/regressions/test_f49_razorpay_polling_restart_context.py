"""F-49: restore Razorpay order context for polling after process restart."""

from __future__ import annotations

import json
from typing import Any

from agentpay.adapters.in_memory.payment_repository import InMemoryPaymentRepository
from agentpay.adapters.razorpay_sandbox_provider import RazorpaySandboxProvider
from agentpay.application.services.reconciliation_service import PaymentReconciler
from agentpay.domain.money import Money
from agentpay.domain.payments import PaymentStatus

KEY_ID = "rzp_test_real12345"
KEY_SECRET = "sec_real_secret_123456"
TENANT = "tenant_restart"
INTENT = "intent_restart"
IDEMPOTENCY = "idem_restart"
ORDER_ID = "order_restart_context"


def _provider(transport: Any) -> RazorpaySandboxProvider:
    return RazorpaySandboxProvider(
        key_id=KEY_ID,
        key_secret=KEY_SECRET,
        transport=transport,
    )


def test_razorpay_polling_after_restart_restores_stored_order_context() -> None:
    """A fresh adapter must query the persisted Razorpay order, not internal attempt ID."""

    def create_transport(req: Any) -> tuple[int, bytes, dict[str, str]]:
        assert req.full_url.endswith("/v1/orders")
        return (
            201,
            json.dumps(
                {
                    "id": ORDER_ID,
                    "status": "created",
                    "amount": 5000,
                    "currency": "USD",
                    "notes": {
                        "tenant_id": TENANT,
                        "intent_id": INTENT,
                        "idempotency_key": IDEMPOTENCY,
                    },
                }
            ).encode(),
            {},
        )

    first_process_provider = _provider(create_transport)
    stored_attempt = first_process_provider.create_payment(
        TENANT, INTENT, Money(5000, "USD"), IDEMPOTENCY
    )
    assert stored_attempt.status is PaymentStatus.CREATED
    repo = InMemoryPaymentRepository()
    repo.save(TENANT, stored_attempt)

    def restarted_transport(req: Any) -> tuple[int, bytes, dict[str, str]]:
        assert req.full_url.endswith(f"/v1/orders/{ORDER_ID}"), (
            f"restart reconciliation must use the persisted provider order ID, not {req.full_url}"
        )
        return (
            200,
            json.dumps(
                {
                    "id": ORDER_ID,
                    "status": "paid",
                    "amount": 5000,
                    "currency": "USD",
                    "amount_paid": 5000,
                    "amount_due": 0,
                    "notes": {
                        "tenant_id": TENANT,
                        "intent_id": INTENT,
                        "idempotency_key": IDEMPOTENCY,
                    },
                }
            ).encode(),
            {},
        )

    restarted_provider = _provider(restarted_transport)
    reconciler = PaymentReconciler(restarted_provider, repo)
    reconciled = reconciler.reconcile_unknown_payment(TENANT, stored_attempt.attempt_id)

    assert reconciled.status is PaymentStatus.CAPTURED
    assert reconciled.amount == Money(5000, "USD")
    assert reconciled.intent_id == INTENT
    assert reconciled.idempotency_key == IDEMPOTENCY
    persisted = repo.get(TENANT, stored_attempt.attempt_id)
    assert persisted is not None and persisted.status is PaymentStatus.CAPTURED
