"""Property 32: Unknown / unmapped event types are inert (Req 22.5).

When a webhook delivery carries an event type not mapped by the verifier
(canonical_event_type is None), WebhookIngestionService SHALL:
1. Return HTTP 200 with status: "IGNORED", reason: "IGNORED_EVENT_TYPE".
2. Persist the event record with status PROCESSED.
3. Add the storage key to the dedup cache.
4. Perform zero financial effects (no payment attempt or order mutations).

Validates: Requirements 22.5, ADR-0008.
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
    InMemoryPaymentRepository,
    InMemoryProviderTransactionMappingRepository,
    InMemoryProviderWebhookEventRepository,
)
from agentpay.adapters.mock.mock_payment_provider import MockPaymentProvider
from agentpay.adapters.webhooks.razorpay_verifier import RazorpayWebhookVerifier
from agentpay.application.services.reconciliation_service import PaymentReconciler
from agentpay.application.services.webhook_ingestion import WebhookIngestionService
from agentpay.application.services.webhook_tenant_resolver import WebhookTenantResolver
from agentpay.domain.payments import WebhookEventStatus
from agentpay.infrastructure.caching.bounded_recent_keys import BoundedRecentKeys


@given(
    unmapped_event=st.sampled_from(
        ["invoice.paid", "subscription.activated", "customer.created", "payout.processed"]
    ),
    entity_id=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789", min_size=6, max_size=16),
)
def test_property_32_unknown_webhook_events_inert(unmapped_event: str, entity_id: str) -> None:
    secret = "rzp_secret_test_prop32"
    verifier = RazorpayWebhookVerifier(secret=secret)

    payment_repo = InMemoryPaymentRepository()
    mapping_repo = InMemoryProviderTransactionMappingRepository()
    event_repo = InMemoryProviderWebhookEventRepository()
    cache = BoundedRecentKeys(max_size=1000)

    resolver = WebhookTenantResolver(mapping_repo=mapping_repo)
    reconciler = PaymentReconciler(
        payment_repo=payment_repo,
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
        "event": unmapped_event,
        "created_at": created_at,
        "payload": {
            "invoice": {
                "entity": {
                    "id": f"inv_{entity_id}",
                    "amount": 5000,
                    "currency": "INR",
                }
            }
        },
    }
    raw_body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    sig = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    headers = {"x-razorpay-signature": sig}

    verified = verifier.verify(headers, raw_body)
    assert verified.canonical_event_type is None

    outcome = ingestion.ingest(
        verified=verified,
        trace_id="tr_prop32",
        request_id="req_prop32",
    )

    # Invariants
    assert outcome.http_status == 200
    assert outcome.status == "IGNORED"
    assert outcome.body.get("status") == "IGNORED"
    assert outcome.body.get("reason") == "IGNORED_EVENT_TYPE"

    # Event must be persisted as PROCESSED with IGNORED_EVENT_TYPE
    stored = event_repo.find_by_provider_event(
        provider=verified.provider,
        event_id=verified.replay_identity.key,
        provider_account_id=verified.provider_account_id,
    )
    assert stored is not None
    assert stored.status == WebhookEventStatus.PROCESSED
    assert stored.entity_reference == "IGNORED_EVENT_TYPE"

    # Must be recorded in dedup cache
    assert verified.replay_identity.storage_key() in cache
