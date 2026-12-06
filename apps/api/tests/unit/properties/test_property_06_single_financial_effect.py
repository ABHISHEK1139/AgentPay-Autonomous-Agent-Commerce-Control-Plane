"""Property 6: Exactly one financial effect under concurrent / replayed deliveries (Req 3.7, 9.3).

When N deliveries of the same webhook event arrive (concurrently or in sequence),
WebhookIngestionService SHALL ensure that:
1. Exactly one delivery transitions state (PROCESSED, HTTP 200).
2. All other deliveries are recognized as DUPLICATE (HTTP 200) or WEBHOOK_IN_PROGRESS (HTTP 409).
3. The underlying payment attempt and order are mutated exactly once.

Validates: Requirements 3.7, 9.3, ADR-0008, F-08, F-29.
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import hmac
import json
import time
from typing import Any

from hypothesis import given
from hypothesis import strategies as st

from agentpay.adapters.in_memory.payment_repository import (
    InMemoryOrderRepository,
    InMemoryPaymentRepository,
    InMemoryProviderTransactionMappingRepository,
    InMemoryProviderWebhookEventRepository,
)
from agentpay.adapters.mock.mock_payment_provider import MockPaymentProvider
from agentpay.adapters.webhooks.razorpay_verifier import RazorpayWebhookVerifier
from agentpay.application.services.reconciliation_service import PaymentReconciler
from agentpay.application.services.webhook_ingestion import WebhookIngestionService, WebhookOutcome
from agentpay.application.services.webhook_tenant_resolver import WebhookTenantResolver
from agentpay.domain.money import Money
from agentpay.domain.payments import (
    Order,
    OrderStatus,
    PaymentAttempt,
    PaymentStatus,
    ProviderTransactionMapping,
)
from agentpay.infrastructure.caching.bounded_recent_keys import BoundedRecentKeys
from properties.strategies import tenant_ids


@given(
    tenant_id=tenant_ids(),
    concurrency=st.integers(min_value=2, max_value=8),
)
def test_property_06_single_financial_effect(tenant_id: str, concurrency: int) -> None:
    secret = "rzp_secret_test_prop06"
    verifier = RazorpayWebhookVerifier(secret=secret)

    payment_repo = InMemoryPaymentRepository()
    order_repo = InMemoryOrderRepository()
    mapping_repo = InMemoryProviderTransactionMappingRepository()
    event_repo = InMemoryProviderWebhookEventRepository()
    cache = BoundedRecentKeys(max_size=1000)

    attempt_id = "att_prop06_01"
    payment_id = "pay_rzp_prop06_01"
    amount = 5000

    attempt = PaymentAttempt(
        attempt_id=attempt_id,
        intent_id="intent_prop06",
        tenant_id=tenant_id,
        amount=Money(amount, "INR"),
        status=PaymentStatus.CREATED,
        idempotency_key="idem_prop06",
        provider="razorpay",
    )
    payment_repo.save(tenant_id, attempt)

    order = Order(
        order_id="ord_prop06",
        tenant_id=tenant_id,
        merchant_id="merch_01",
        buyer_id="buyer_01",
        agent_id="agent_01",
        variant_id="var_01",
        quantity=1,
        total_amount=Money(amount, "INR"),
        status=OrderStatus.PENDING_PAYMENT,
        payment_attempt_id=attempt_id,
    )
    order_repo.save(tenant_id, order)

    mapping = ProviderTransactionMapping(
        mapping_id="map_prop06",
        tenant_id=tenant_id,
        attempt_id=attempt_id,
        provider="razorpay",
        provider_payment_id=payment_id,
    )
    mapping_repo.save(mapping)

    resolver = WebhookTenantResolver(mapping_repo=mapping_repo)
    reconciler = PaymentReconciler(
        payment_repo=payment_repo,
        order_repo=order_repo,
        payment_provider=MockPaymentProvider(),
        provider_mapping_repo=mapping_repo,
        webhook_event_repo=event_repo,
    )
    ingestion = WebhookIngestionService(
        dedup_cache=cache,
        webhook_event_repo=event_repo,
        tenant_resolver=resolver,
        reconciler=reconciler,
    )

    created_at = int(time.time())
    payload: dict[str, Any] = {
        "event": "payment.captured",
        "created_at": created_at,
        "payload": {
            "payment": {
                "entity": {
                    "id": payment_id,
                    "amount": amount,
                    "currency": "INR",
                    "status": "captured",
                }
            }
        },
    }
    raw_body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    sig = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    headers = {"x-razorpay-signature": sig}

    verified = verifier.verify(headers, raw_body)

    results: list[WebhookOutcome] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as executor:
        futures = [
            executor.submit(ingestion.ingest, verified, f"tr_prop06_{i}", f"req_{i}")
            for i in range(concurrency)
        ]
        for f in concurrent.futures.as_completed(futures):
            results.append(f.result())

    # Exactly 1 result must be PROCESSED
    processed_count = sum(1 for r in results if r.status == "PROCESSED")
    duplicate_or_in_progress = sum(
        1
        for r in results
        if r.status == "DUPLICATE"
        or (r.http_status == 409 and r.body.get("error", {}).get("code") == "WEBHOOK_IN_PROGRESS")
    )

    assert processed_count == 1
    assert processed_count + duplicate_or_in_progress == concurrency

    # Final payment status must be CAPTURED
    final_payment = payment_repo.get(tenant_id, attempt_id)
    assert final_payment is not None
    assert final_payment.status == PaymentStatus.CAPTURED

    # Final order status must be CONFIRMED
    final_order = order_repo.get(tenant_id, "ord_prop06")
    assert final_order is not None
    assert final_order.status == OrderStatus.CONFIRMED
