"""Property 33: Out-of-order webhook delivery is confluent (Req 22.6).

Regardless of whether payment.authorized arrives before payment.captured,
or payment.captured arrives before payment.authorized, the final states
SHALL be confluent:
1. PaymentAttempt status is CAPTURED.
2. Order status is CONFIRMED.
3. Monotonic confluence: When payment is already CAPTURED, a late-arriving
   payment.authorized delivery is ignored without error.

Validates: Requirements 22.6, ADR-0008.
"""

from __future__ import annotations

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
from agentpay.application.services.webhook_ingestion import WebhookIngestionService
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
    amount=st.integers(min_value=100, max_value=1_000_000),
)
def test_property_33_out_of_order_confluence(tenant_id: str, amount: int) -> None:
    secret = "rzp_secret_test_prop33"
    verifier = RazorpayWebhookVerifier(secret=secret)

    def _setup_system(
        attempt_id: str, payment_id: str
    ) -> tuple[
        WebhookIngestionService,
        InMemoryPaymentRepository,
        InMemoryOrderRepository,
    ]:
        payment_repo = InMemoryPaymentRepository()
        order_repo = InMemoryOrderRepository()
        mapping_repo = InMemoryProviderTransactionMappingRepository()
        event_repo = InMemoryProviderWebhookEventRepository()
        cache = BoundedRecentKeys(max_size=1000)

        attempt = PaymentAttempt(
            attempt_id=attempt_id,
            intent_id=f"intent_{attempt_id}",
            tenant_id=tenant_id,
            amount=Money(amount, "INR"),
            status=PaymentStatus.CREATED,
            idempotency_key=f"idem_{attempt_id}",
            provider="razorpay",
        )
        payment_repo.save(tenant_id, attempt)

        order = Order(
            order_id=f"ord_{attempt_id}",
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
            mapping_id=f"map_{attempt_id}",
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
        return ingestion, payment_repo, order_repo

    def _make_delivery(
        event: str, payment_id: str, created_at: int
    ) -> tuple[dict[str, str], bytes]:
        payload: dict[str, Any] = {
            "event": event,
            "created_at": created_at,
            "payload": {
                "payment": {
                    "entity": {
                        "id": payment_id,
                        "amount": amount,
                        "currency": "INR",
                        "status": "captured" if event == "payment.captured" else "authorized",
                    }
                }
            },
        }
        raw_body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
        sig = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
        return {"x-razorpay-signature": sig}, raw_body

    now = int(time.time())

    # --- Sequence A: authorized THEN captured ---
    ingestion_a, pay_repo_a, ord_repo_a = _setup_system("att_seq_a", "pay_seq_a")
    h_auth_a, b_auth_a = _make_delivery("payment.authorized", "pay_seq_a", now)
    h_capt_a, b_capt_a = _make_delivery("payment.captured", "pay_seq_a", now + 1)

    v_auth_a = verifier.verify(h_auth_a, b_auth_a)
    out_auth_a = ingestion_a.ingest(v_auth_a, trace_id="tr_seq_a_1")
    assert out_auth_a.http_status == 200

    v_capt_a = verifier.verify(h_capt_a, b_capt_a)
    out_capt_a = ingestion_a.ingest(v_capt_a, trace_id="tr_seq_a_2")
    assert out_capt_a.http_status == 200

    final_pay_a = pay_repo_a.get(tenant_id, "att_seq_a")
    final_ord_a = ord_repo_a.get(tenant_id, "ord_att_seq_a")
    assert final_pay_a is not None and final_pay_a.status == PaymentStatus.CAPTURED
    assert final_ord_a is not None and final_ord_a.status == OrderStatus.CONFIRMED

    # --- Sequence B: captured THEN authorized (out-of-order) ---
    ingestion_b, pay_repo_b, ord_repo_b = _setup_system("att_seq_b", "pay_seq_b")
    h_capt_b, b_capt_b = _make_delivery("payment.captured", "pay_seq_b", now + 1)
    h_auth_b, b_auth_b = _make_delivery("payment.authorized", "pay_seq_b", now)

    v_capt_b = verifier.verify(h_capt_b, b_capt_b)
    out_capt_b = ingestion_b.ingest(v_capt_b, trace_id="tr_seq_b_1")
    assert out_capt_b.http_status == 200

    # Arriving late: payment.authorized
    v_auth_b = verifier.verify(h_auth_b, b_auth_b)
    out_auth_b = ingestion_b.ingest(v_auth_b, trace_id="tr_seq_b_2")
    # Must succeed (200) without regressing status or raising error
    assert out_auth_b.http_status == 200

    final_pay_b = pay_repo_b.get(tenant_id, "att_seq_b")
    final_ord_b = ord_repo_b.get(tenant_id, "ord_att_seq_b")
    assert final_pay_b is not None and final_pay_b.status == PaymentStatus.CAPTURED
    assert final_ord_b is not None and final_ord_b.status == OrderStatus.CONFIRMED
