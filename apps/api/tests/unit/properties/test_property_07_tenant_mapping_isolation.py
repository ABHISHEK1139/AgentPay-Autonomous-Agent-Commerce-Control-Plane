"""Property 7: Tenant mapping isolation and hint validation (Req 4.1, 4.2, 4.3, 4.4).

Webhook tenant resolution SHALL operate strictly via internal mapping records:
1. When no mapping exists, delivery is quarantined (HTTP 202, UNRESOLVED_WEBHOOK_TRANSACTION)
   and a SECURITY_ALERT is emitted under SYSTEM.
2. When multiple mappings disagree across tenants, delivery is quarantined (HTTP 202,
   AMBIGUOUS_TRANSACTION_MAPPING) and a SECURITY_ALERT is emitted under SYSTEM.
3. When a valid mapping exists but request headers/body assert a conflicting tenant ID,
   delivery is quarantined (HTTP 202, TENANT_HINT_MISMATCH) and a SECURITY_ALERT is
   emitted under the MAPPED tenant.
4. Tenant hints NEVER override the database mapping.

Validates: Requirements 4.1, 4.2, 4.3, 4.4, ADR-0008, F-03, F-30.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from typing import Any

from hypothesis import given

from agentpay.adapters.in_memory.audit_ledger import InMemoryAuditLedger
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
from agentpay.domain.audit import AuditEventType
from agentpay.domain.money import Money
from agentpay.domain.payments import (
    PaymentAttempt,
    PaymentStatus,
    ProviderTransactionMapping,
)
from agentpay.infrastructure.caching.bounded_recent_keys import BoundedRecentKeys
from properties.strategies import distinct_tenant_pairs


@given(
    tenants=distinct_tenant_pairs(),
)
def test_property_07_tenant_mapping_isolation(tenants: tuple[str, str]) -> None:
    tenant_a, tenant_b = tenants
    secret = "rzp_secret_test_prop07"
    verifier = RazorpayWebhookVerifier(secret=secret)

    payment_repo = InMemoryPaymentRepository()
    order_repo = InMemoryOrderRepository()
    mapping_repo = InMemoryProviderTransactionMappingRepository()
    event_repo = InMemoryProviderWebhookEventRepository()
    audit_ledger = InMemoryAuditLedger()
    cache = BoundedRecentKeys(max_size=1000)

    resolver = WebhookTenantResolver(mapping_repo=mapping_repo)
    reconciler = PaymentReconciler(
        payment_repo=payment_repo,
        order_repo=order_repo,
        payment_provider=MockPaymentProvider(),
        provider_mapping_repo=mapping_repo,
        audit_ledger=audit_ledger,
        webhook_event_repo=event_repo,
    )
    ingestion = WebhookIngestionService(
        dedup_cache=cache,
        webhook_event_repo=event_repo,
        tenant_resolver=resolver,
        reconciler=reconciler,
        audit_ledger=audit_ledger,
    )

    created_at = int(time.time())

    def _build_signed(
        payment_id: str, extra_headers: dict[str, str] | None = None
    ) -> tuple[dict[str, str], bytes]:
        payload: dict[str, Any] = {
            "event": "payment.captured",
            "created_at": created_at,
            "payload": {
                "payment": {
                    "entity": {
                        "id": payment_id,
                        "amount": 5000,
                        "currency": "INR",
                        "status": "captured",
                    }
                }
            },
        }
        raw_body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
        sig = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
        headers = {**(extra_headers or {}), "x-razorpay-signature": sig}
        return headers, raw_body

    # Case 1: Unmapped transaction -> 202 QUARANTINED + SECURITY_ALERT under SYSTEM
    h1, b1 = _build_signed("pay_unmapped_01")
    v1 = verifier.verify(h1, b1)
    out1 = ingestion.ingest(v1, trace_id="tr_p7_1")
    assert out1.http_status == 202
    assert out1.status == "QUARANTINED"
    assert out1.body.get("status") == "QUARANTINED"
    unmapped_alerts = [
        e
        for e in audit_ledger.get_events("SYSTEM")
        if e.event_type == AuditEventType.SECURITY_ALERT
        and e.data.get("reason") == "UNRESOLVED_WEBHOOK_TRANSACTION"
    ]
    assert len(unmapped_alerts) >= 1

    # Case 2: Conflicting / Ambiguous mappings across tenant_a and tenant_b
    mapping_repo.save(
        ProviderTransactionMapping(
            mapping_id="map_ambig_a",
            tenant_id=tenant_a,
            attempt_id="att_a",
            provider="razorpay",
            provider_payment_id="pay_ambig_01",
        )
    )
    mapping_repo.save(
        ProviderTransactionMapping(
            mapping_id="map_ambig_b",
            tenant_id=tenant_b,
            attempt_id="att_b",
            provider="razorpay",
            provider_payment_id="pay_ambig_01",
        )
    )
    h2, b2 = _build_signed("pay_ambig_01")
    v2 = verifier.verify(h2, b2)
    out2 = ingestion.ingest(v2, trace_id="tr_p7_2")
    assert out2.http_status == 202
    assert out2.status == "QUARANTINED"
    assert out2.body.get("status") == "QUARANTINED"
    ambig_alerts = [
        e
        for e in audit_ledger.get_events("SYSTEM")
        if e.event_type == AuditEventType.SECURITY_ALERT
        and e.data.get("reason") == "AMBIGUOUS_PROVIDER_MAPPING"
    ]
    assert len(ambig_alerts) >= 1

    # Case 3: Valid mapping under tenant_a, but header hint asserts tenant_b
    payment_repo.save(
        tenant_a,
        PaymentAttempt(
            attempt_id="att_valid_a",
            intent_id="intent_p7",
            tenant_id=tenant_a,
            amount=Money(5000, "INR"),
            status=PaymentStatus.CREATED,
            idempotency_key="idem_p7",
            provider="razorpay",
        ),
    )
    mapping_repo.save(
        ProviderTransactionMapping(
            mapping_id="map_valid_a",
            tenant_id=tenant_a,
            attempt_id="att_valid_a",
            provider="razorpay",
            provider_payment_id="pay_mismatch_01",
        )
    )
    h3, b3 = _build_signed("pay_mismatch_01", extra_headers={"X-Tenant-ID": tenant_b})
    v3 = verifier.verify(h3, b3)
    out3 = ingestion.ingest(v3, trace_id="tr_p7_3")
    assert out3.http_status == 202
    assert out3.status == "QUARANTINED"
    assert out3.body.get("status") == "QUARANTINED"
    # SECURITY_ALERT must be logged under mapped tenant (tenant_a)
    mismatch_alerts = [
        e
        for e in audit_ledger.get_events(tenant_a)
        if e.event_type == AuditEventType.SECURITY_ALERT
        and e.data.get("reason") == "TENANT_HINT_MISMATCH"
    ]
    assert len(mismatch_alerts) >= 1
