"""Centralized Webhook Ingestion Service (§41, §42, §49, §61, ADR-0008, Req 3, 4, 9, 22)."""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from typing import Any, Literal

from agentpay.application.ports.audit_port import AuditLedger
from agentpay.application.ports.payment_port import ProviderWebhookEventRepository
from agentpay.application.ports.webhook_port import VerifiedWebhook, WebhookDedupCache
from agentpay.application.services.reconciliation_service import PaymentReconciler
from agentpay.application.services.webhook_tenant_resolver import (
    Ambiguous,
    Unmapped,
    WebhookTenantResolver,
)
from agentpay.domain.audit import AuditEventType
from agentpay.domain.errors import DomainError
from agentpay.domain.payments import WebhookEventStatus

logger = logging.getLogger("agentpay.webhooks")


@dataclass(frozen=True, slots=True)
class WebhookOutcome:
    status: Literal["PROCESSED", "DUPLICATE", "QUARANTINED", "IGNORED", "FAILED"]
    http_status: int
    body: dict[str, Any]


class WebhookIngestionService:
    """Coordinates deduplication, persistence, tenant resolution, and reconciliation."""

    def __init__(
        self,
        dedup_cache: WebhookDedupCache,
        webhook_event_repo: ProviderWebhookEventRepository,
        tenant_resolver: WebhookTenantResolver,
        reconciler: PaymentReconciler,
        audit_ledger: AuditLedger | None = None,
    ) -> None:
        self.dedup_cache = dedup_cache
        self.webhook_event_repo = webhook_event_repo
        self.tenant_resolver = tenant_resolver
        self.reconciler = reconciler
        self.audit_ledger = audit_ledger

    def ingest(
        self,
        verified: VerifiedWebhook,
        trace_id: str,
        request_id: str = "",
    ) -> WebhookOutcome:
        storage_key = verified.replay_identity.storage_key()

        # 1. Fast-Path: In-memory Bounded Deduplication Cache
        if storage_key in self.dedup_cache:
            return WebhookOutcome(
                status="DUPLICATE",
                http_status=200,
                body={
                    "status": "DUPLICATE",
                    "provider": verified.provider,
                    "previous_status": "PROCESSED",
                    "request_id": request_id,
                },
            )

        # 2. Durable Atomic Claim in Repository
        claimed_event, is_new = self.webhook_event_repo.claim_event(
            provider=verified.replay_identity.provider,
            provider_account_id=verified.replay_identity.account_id,
            event_id=verified.replay_identity.key,
            payload_hash=verified.payload_hash,
            event_type=verified.raw_event_type,
            trace_id=trace_id,
            delivery_id=verified.delivery_id,
            replay_identity_version=2,
        )

        if not is_new:
            if claimed_event.status == WebhookEventStatus.PROCESSING:
                return WebhookOutcome(
                    status="DUPLICATE",
                    http_status=409,
                    body={
                        "error": {
                            "code": "WEBHOOK_IN_PROGRESS",
                            "message": f"Webhook event '{storage_key}' is currently being processed",
                            "request_id": request_id,
                        }
                    },
                )

            # Check for payload tampering / mismatch on authentic replay
            if (
                claimed_event.payload_hash
                and claimed_event.payload_hash != verified.payload_hash
                and self.audit_ledger
            ):
                self.audit_ledger.record_event(
                    event_type=AuditEventType.SECURITY_ALERT,
                    action_id=f"payload_mismatch_{uuid.uuid4().hex[:12]}",
                    tenant_id="SYSTEM",
                    actor="webhook_ingestion",
                    data={
                        "reason": "WEBHOOK_PAYLOAD_MISMATCH",
                        "provider": verified.provider,
                        "storage_key": storage_key,
                    },
                    trace_id=trace_id,
                )

            self.dedup_cache.add(storage_key)
            return WebhookOutcome(
                status="DUPLICATE",
                http_status=200,
                body={
                    "status": "DUPLICATE",
                    "provider": verified.provider,
                    "previous_status": claimed_event.status.value,
                    "request_id": request_id,
                },
            )

        # 3. Unmapped Event Types are Inert (Req 22.5, Property 32)
        if verified.canonical_event_type is None:
            self.webhook_event_repo.save(
                claimed_event.mark_processed(entity_reference="IGNORED_EVENT_TYPE")
            )
            self.dedup_cache.add(storage_key)
            return WebhookOutcome(
                status="IGNORED",
                http_status=200,
                body={
                    "status": "IGNORED",
                    "reason": "IGNORED_EVENT_TYPE",
                    "event_type": verified.raw_event_type,
                    "request_id": request_id,
                },
            )

        # 4. Generic Route Provider Route Check (ADR-0008 Refinement 6)
        if (
            verified.provider == "generic"
            or getattr(verified.replay_identity, "provider", "") == "generic"
        ):
            payload_provider = str(verified.payload.get("provider") or "").strip().lower()
            if payload_provider in ("razorpay", "stripe"):
                self.webhook_event_repo.save(
                    claimed_event.mark_quarantined("PROVIDER_ROUTE_MISMATCH")
                )
                self.dedup_cache.add(storage_key)
                return WebhookOutcome(
                    status="QUARANTINED",
                    http_status=202,
                    body={
                        "status": "QUARANTINED",
                        "event_record_id": claimed_event.id,
                        "request_id": request_id,
                    },
                )

        # 5. Resolve Tenant Exclusively via Mapping Repository (F-03, F-30)
        resolution = self.tenant_resolver.resolve(
            provider=verified.provider,
            provider_payment_id=verified.provider_payment_id,
            account_id=verified.provider_account_id,
        )

        if isinstance(resolution, (Unmapped, Ambiguous)):
            quarantine_reason = (
                "AMBIGUOUS_PROVIDER_MAPPING"
                if isinstance(resolution, Ambiguous)
                else "UNRESOLVED_WEBHOOK_TRANSACTION"
            )
            self.webhook_event_repo.save(claimed_event.mark_quarantined(quarantine_reason))
            self.dedup_cache.add(storage_key)

            if self.audit_ledger:
                self.audit_ledger.record_event(
                    event_type=AuditEventType.SECURITY_ALERT,
                    action_id=f"quarantine_{uuid.uuid4().hex[:12]}",
                    tenant_id="SYSTEM",
                    actor="webhook_quarantine",
                    data={
                        "reason": quarantine_reason,
                        "provider": verified.provider,
                        "provider_payment_id": verified.provider_payment_id,
                        "raw_event_type": verified.raw_event_type,
                    },
                    trace_id=trace_id,
                )
            return WebhookOutcome(
                status="QUARANTINED",
                http_status=202,
                body={
                    "status": "QUARANTINED",
                    "event_record_id": claimed_event.id,
                    "request_id": request_id,
                },
            )

        # 6. Tenant Hint Validation (Req 4.2, Property 7)
        mapped_tenant = resolution.tenant_id
        for hint in verified.tenant_hints:
            if hint and hint.strip() and hint.strip() != mapped_tenant:
                self.webhook_event_repo.save(claimed_event.mark_quarantined("TENANT_HINT_MISMATCH"))
                self.dedup_cache.add(storage_key)

                if self.audit_ledger:
                    self.audit_ledger.record_event(
                        event_type=AuditEventType.SECURITY_ALERT,
                        action_id=f"hint_mismatch_{uuid.uuid4().hex[:12]}",
                        tenant_id=mapped_tenant,  # Audit under mapped owner
                        actor="webhook_quarantine",
                        data={
                            "reason": "TENANT_HINT_MISMATCH",
                            "provider": verified.provider,
                            "provider_payment_id": verified.provider_payment_id,
                            "mapped_tenant": mapped_tenant,
                            "asserted_tenant_hint": hint.strip(),
                        },
                        trace_id=trace_id,
                    )
                return WebhookOutcome(
                    status="QUARANTINED",
                    http_status=202,
                    body={
                        "status": "QUARANTINED",
                        "event_record_id": claimed_event.id,
                        "request_id": request_id,
                    },
                )

        # 7. Execute Reconciliation with Mapped Tenant
        reconcile_payload = dict(verified.payload)
        reconcile_payload["provider"] = verified.provider
        if verified.provider_payment_id:
            reconcile_payload["provider_payment_id"] = verified.provider_payment_id
        reconcile_payload["attempt_id"] = resolution.attempt_id
        reconcile_payload["tenant_id"] = mapped_tenant
        reconcile_payload["event_type"] = verified.canonical_event_type
        if verified.currency:
            reconcile_payload.setdefault("currency", verified.currency)
        if verified.amount_minor is not None:
            reconcile_payload.setdefault("amount_minor", verified.amount_minor)

        try:
            reconcile_result = self.reconciler.reconcile_webhook_event(
                tenant_id=mapped_tenant,
                event_type=verified.canonical_event_type,
                payload=reconcile_payload,
                trace_id=trace_id,
            )
        except DomainError as err:
            self.webhook_event_repo.save(claimed_event.mark_failed(err.code))
            return WebhookOutcome(
                status="FAILED",
                http_status=400,
                body={
                    "error": {
                        "code": err.code,
                        "message": str(err),
                        "request_id": request_id,
                        "details": getattr(err, "details", {}),
                    }
                },
            )
        except Exception as err:
            logger.exception("Webhook reconciliation failed: %s", err)
            self.webhook_event_repo.save(claimed_event.mark_failed("RECONCILIATION_FAILED"))
            return WebhookOutcome(
                status="FAILED",
                http_status=500,
                body={
                    "error": {
                        "code": "RECONCILIATION_FAILED",
                        "message": "An unexpected error occurred during webhook reconciliation",
                        "request_id": request_id,
                    }
                },
            )

        if reconcile_result.get("status") == "QUARANTINED":
            self.webhook_event_repo.save(
                claimed_event.mark_quarantined("UNRESOLVED_WEBHOOK_TRANSACTION")
            )
            self.dedup_cache.add(storage_key)
            return WebhookOutcome(
                status="QUARANTINED",
                http_status=202,
                body={
                    "status": "QUARANTINED",
                    "event_record_id": claimed_event.id,
                    "request_id": request_id,
                },
            )

        entity_ref = str(
            reconcile_result.get("attempt_id") or reconcile_result.get("order_id") or ""
        )
        self.webhook_event_repo.save(claimed_event.mark_processed(entity_reference=entity_ref))
        self.dedup_cache.add(storage_key)
        reconcile_result["status"] = "PROCESSED"
        return WebhookOutcome(
            status="PROCESSED",
            http_status=200,
            body=reconcile_result,
        )
