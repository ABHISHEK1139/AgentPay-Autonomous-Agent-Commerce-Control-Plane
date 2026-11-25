"""Regression reproduction for Finding F-31 (Task 4.1).

Validates: Requirements 2.2, 2.3, 1.3, 18.11, §0.4, §122, §123.
Issue: Razorpay webhook handler defaults missing currency to 'INR'.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from typing import Any

from agentpay.api.app import ApiTestClient
from agentpay.api.factory import create_app
from agentpay.domain.money import Money
from agentpay.domain.payments import (
    Order,
    OrderStatus,
    PaymentAttempt,
    PaymentStatus,
    ProviderTransactionMapping,
)


def test_f31_razorpay_webhook_does_not_default_currency_to_inr() -> None:
    """F-31: When currency is omitted from Razorpay payload, verifier must not default to 'INR'."""
    app = create_app()
    client = ApiTestClient(app)
    secret = app.razorpay_webhook_secret
    assert secret is not None

    tenant_id = "tenant_01"
    attempt = PaymentAttempt(
        attempt_id="att_test_01",
        intent_id="intent_test_01",
        tenant_id=tenant_id,
        amount=Money(10000, "INR"),
        status=PaymentStatus.CREATED,
        idempotency_key="idem_f31_01",
        provider="razorpay",
    )
    assert app.orchestrator._payment_repo is not None
    app.orchestrator._payment_repo.save(tenant_id, attempt)

    order = Order(
        order_id="ord_test_01",
        tenant_id=tenant_id,
        merchant_id="merch_01",
        buyer_id="user_01",
        agent_id="agent_01",
        variant_id="var_01",
        quantity=1,
        total_amount=Money(10000, "INR"),
        status=OrderStatus.PENDING_PAYMENT,
        payment_attempt_id="att_test_01",
    )
    assert app.orchestrator._order_repo is not None
    app.orchestrator._order_repo.save(tenant_id, order)

    mapping = ProviderTransactionMapping(
        mapping_id="map_f31_01",
        tenant_id=tenant_id,
        attempt_id="att_test_01",
        provider="razorpay",
        provider_payment_id="pay_rzp_f31_01",
    )
    app.provider_mapping_repo.save(mapping)

    # Payload with currency completely omitted from payment entity and root
    payload: dict[str, Any] = {
        "event": "payment.captured",
        "created_at": int(time.time()),
        "payload": {
            "payment": {
                "entity": {
                    "id": "pay_rzp_f31_01",
                    "amount": 10000,
                    # No currency!
                    "status": "captured",
                }
            }
        },
    }
    raw_body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    sig = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()

    resp = client.request(
        "POST",
        "/api/v1/webhooks/razorpay",
        headers={"X-Razorpay-Signature": sig},
        raw_body=raw_body,
        auth=False,
    )

    # UNMODIFIED: Currency is forcefully defaulted to "INR" in app.py:1648 and succeeds with 200
    # FIXED: Missing currency is rejected as invalid input (400 INVALID_PAYLOAD or 400 INVALID_PAYMENT), NEVER defaulted to "INR"
    assert resp.status_code == 400, f"Expected 400 for missing currency, got {resp.status_code}"
