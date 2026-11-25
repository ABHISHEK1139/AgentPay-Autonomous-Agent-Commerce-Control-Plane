"""Regression reproduction for Finding F-02 (Task 4.1).

Validates: Requirements 2.2, 2.3, 3.1, 3.3, 3.6, ADR-0008.
Issue: Razorpay dedup key is derived from unsigned X-Razorpay-Event-Id header before
the signed body, and no created_at timestamp freshness bound is enforced.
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


def test_f02_razorpay_header_mutation_does_not_evade_replay_defense() -> None:
    """F-02: Mutating the unsigned X-Razorpay-Event-Id header on an identical body must be detected as DUPLICATE."""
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
        idempotency_key="idem_f02_01",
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
        mapping_id="map_f02_01",
        tenant_id=tenant_id,
        attempt_id="att_test_01",
        provider="razorpay",
        provider_payment_id="pay_rzp_f02_01",
    )
    app.provider_mapping_repo.save(mapping)

    payload: dict[str, Any] = {
        "event": "payment.captured",
        "created_at": int(time.time()),
        "payload": {
            "payment": {
                "entity": {
                    "id": "pay_rzp_f02_01",
                    "amount": 10000,
                    "currency": "INR",
                    "status": "captured",
                }
            }
        },
    }
    raw_body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    sig = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()

    # Delivery 1: Header event ID evt_header_alpha
    r1 = client.request(
        "POST",
        "/api/v1/webhooks/razorpay",
        headers={"X-Razorpay-Signature": sig, "X-Razorpay-Event-Id": "evt_header_alpha"},
        raw_body=raw_body,
        auth=False,
    )
    assert r1.status_code == 200

    # Delivery 2: Exact same signed body, but attacker sends a fresh header evt_header_bravo
    r2 = client.request(
        "POST",
        "/api/v1/webhooks/razorpay",
        headers={"X-Razorpay-Signature": sig, "X-Razorpay-Event-Id": "evt_header_bravo"},
        raw_body=raw_body,
        auth=False,
    )

    # UNMODIFIED: Treats evt_header_bravo as a brand new event because header was used -> status: "PROCESSED"
    # FIXED: Replay identity is derived from signed body only; returns 200 DUPLICATE
    assert r2.status_code == 200
    assert r2.body.get("status") == "DUPLICATE", f"Expected DUPLICATE status, got: {r2.body}"
