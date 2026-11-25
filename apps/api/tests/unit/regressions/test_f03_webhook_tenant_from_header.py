"""Regression reproduction for Finding F-03 (Task 6.1).

Validates: Requirements 2.2, 2.3, 4.1, 4.2, 4.3, ADR-0008, TM-02.
Issue: Webhook handlers and PaymentReconciler resolve tenant from unsigned X-Tenant-ID
header in the absence of a pre-persisted ProviderTransactionMapping.
"""

from __future__ import annotations

from typing import Any

from agentpay.api.app import ApiTestClient
from agentpay.api.factory import create_app
from agentpay.domain.money import Money
from agentpay.domain.payments import (
    Order,
    OrderStatus,
    PaymentAttempt,
    PaymentStatus,
)


def test_f03_unmapped_webhook_with_asserted_tenant_is_quarantined() -> None:
    """F-03: An unmapped transaction must be quarantined (202), never executed in caller-asserted tenant."""
    app = create_app()
    client = ApiTestClient(app)

    # Seed PaymentAttempt and Order in tenant_01, but do NOT seed any ProviderTransactionMapping
    tenant_id = "tenant_01"
    attempt = PaymentAttempt(
        attempt_id="att_test_01",
        intent_id="intent_test_01",
        tenant_id=tenant_id,
        amount=Money(10000, "INR"),
        status=PaymentStatus.CREATED,
        idempotency_key="idem_f03_01",
        provider="mock",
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

    # Payload with unmapped provider payment ID
    payload: dict[str, Any] = {
        "event_id": "evt_f03_unmapped_01",
        "event_type": "payment.captured",
        "attempt_id": "att_test_01",
        "provider_payment_id": "prov_tx_unmapped_f03",
    }

    # Caller asserts tenant_01 via header
    resp = client.post_webhook(
        "payment.captured",
        payload=payload,
        tenant_id="tenant_01",
    )

    # UNMODIFIED: Resolves tenant_01 from header, finds attempt in tenant_01, reconciles with 200 PROCESSED!
    # FIXED: Must quarantine with HTTP 202 QUARANTINED because no mapping exists in provider_mapping_repo
    assert resp.status_code == 202, f"Expected 202 QUARANTINED, got {resp.status_code}: {resp.body}"
    assert resp.body.get("status") == "QUARANTINED"
