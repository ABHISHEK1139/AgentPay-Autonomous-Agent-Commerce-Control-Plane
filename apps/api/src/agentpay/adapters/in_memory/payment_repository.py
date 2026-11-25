"""Thread-safe, tenant-partitioned in-memory repositories for Payments, Orders, and Idempotency (§39, §41, §42, §49)."""

from __future__ import annotations

import threading
import uuid

from agentpay.application.ports.payment_port import (
    IdempotencyStore,
    OrderRepository,
    PaymentRepository,
    ProviderTransactionMappingRepository,
    ProviderWebhookEventRepository,
    RefundRepository,
)
from agentpay.domain.errors import CrossTenantAccessError
from agentpay.domain.payments import (
    TRANSIENT_WEBHOOK_ERROR_CODES,
    IdempotencyRecord,
    Order,
    PaymentAttempt,
    PaymentStatus,
    ProviderTransactionMapping,
    ProviderWebhookEvent,
    Refund,
    WebhookEventStatus,
)


class InMemoryPaymentRepository(PaymentRepository):
    """Thread-safe in-memory store for PaymentAttempts."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # tenant_id -> attempt_id -> PaymentAttempt
        self._attempts: dict[str, dict[str, PaymentAttempt]] = {}

    def get(self, tenant_id: str, attempt_id: str) -> PaymentAttempt | None:
        with self._lock:
            return self._attempts.get(tenant_id, {}).get(attempt_id)

    def save(self, tenant_id: str, attempt: PaymentAttempt) -> None:
        if attempt.tenant_id != tenant_id:
            raise CrossTenantAccessError(
                f"PaymentAttempt tenant '{attempt.tenant_id}' does not match context '{tenant_id}'"
            )
        with self._lock:
            tenant_store = self._attempts.setdefault(tenant_id, {})
            tenant_store[attempt.attempt_id] = attempt

    def list_by_status(
        self,
        status: PaymentStatus,
        tenant_id: str | None = None,
    ) -> list[PaymentAttempt]:
        with self._lock:
            results: list[PaymentAttempt] = []
            if tenant_id is not None:
                tenant_store = self._attempts.get(tenant_id, {})
                for a in tenant_store.values():
                    if a.status == status:
                        results.append(a)
            else:
                for tenant_store in self._attempts.values():
                    for a in tenant_store.values():
                        if a.status == status:
                            results.append(a)
            return results


class InMemoryRefundRepository(RefundRepository):
    """Thread-safe in-memory store for Refunds."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # tenant_id -> refund_id -> Refund
        self._refunds: dict[str, dict[str, Refund]] = {}

    def get(self, tenant_id: str, refund_id: str) -> Refund | None:
        with self._lock:
            return self._refunds.get(tenant_id, {}).get(refund_id)

    def save(self, tenant_id: str, refund: Refund) -> None:
        if refund.tenant_id != tenant_id:
            raise CrossTenantAccessError(
                f"Refund tenant '{refund.tenant_id}' does not match context '{tenant_id}'"
            )
        with self._lock:
            tenant_store = self._refunds.setdefault(tenant_id, {})
            tenant_store[refund.refund_id] = refund

    def list_for_payment_attempt(self, tenant_id: str, payment_attempt_id: str) -> list[Refund]:
        with self._lock:
            return [
                refund
                for refund in self._refunds.get(tenant_id, {}).values()
                if refund.payment_attempt_id == payment_attempt_id
            ]


class InMemoryOrderRepository(OrderRepository):
    """Thread-safe in-memory store for Orders."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # tenant_id -> order_id -> Order
        self._orders: dict[str, dict[str, Order]] = {}

    def get(self, tenant_id: str, order_id: str) -> Order | None:
        with self._lock:
            return self._orders.get(tenant_id, {}).get(order_id)

    def find_by_payment_attempt(self, tenant_id: str, attempt_id: str) -> Order | None:
        with self._lock:
            for candidate in self._orders.get(tenant_id, {}).values():
                if candidate.payment_attempt_id == attempt_id or candidate.order_id == attempt_id:
                    return candidate
            return None

    def find_all_by_payment_attempt(self, tenant_id: str, attempt_id: str) -> list[Order]:
        with self._lock:
            results: list[Order] = []
            for candidate in self._orders.get(tenant_id, {}).values():
                if candidate.payment_attempt_id == attempt_id or candidate.order_id == attempt_id:
                    results.append(candidate)
            return sorted(results, key=lambda o: o.created_at)

    def save(self, tenant_id: str, order: Order) -> None:
        if order.tenant_id != tenant_id:
            raise CrossTenantAccessError(
                f"Order tenant '{order.tenant_id}' does not match context '{tenant_id}'"
            )
        with self._lock:
            tenant_store = self._orders.setdefault(tenant_id, {})
            tenant_store[order.order_id] = order


class InMemoryIdempotencyStore(IdempotencyStore):
    """Thread-safe in-memory store for IdempotencyRecords (§42)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # tenant_id -> key -> IdempotencyRecord
        self._records: dict[str, dict[str, IdempotencyRecord]] = {}

    def get(self, tenant_id: str, key: str) -> IdempotencyRecord | None:
        with self._lock:
            return self._records.get(tenant_id, {}).get(key)

    def save(self, tenant_id: str, record: IdempotencyRecord) -> None:
        if record.tenant_id != tenant_id:
            raise CrossTenantAccessError(
                f"IdempotencyRecord tenant '{record.tenant_id}' does not match context '{tenant_id}'"
            )
        with self._lock:
            tenant_store = self._records.setdefault(tenant_id, {})
            tenant_store[record.key] = record


class InMemoryProviderTransactionMappingRepository(ProviderTransactionMappingRepository):
    """Thread-safe in-memory store for ProviderTransactionMappings (§39, §41, §49)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._by_id: dict[str, ProviderTransactionMapping] = {}
        # (provider, provider_transaction_id, provider_account_id) -> ProviderTransactionMapping
        self._by_provider_tx: dict[tuple[str, str, str | None], ProviderTransactionMapping] = {}
        # (tenant_id, attempt_id) -> ProviderTransactionMapping
        self._by_attempt: dict[tuple[str, str], ProviderTransactionMapping] = {}

    def save(self, mapping: ProviderTransactionMapping) -> None:
        with self._lock:
            self._by_id[mapping.mapping_id] = mapping
            self._by_provider_tx[
                (mapping.provider, mapping.provider_payment_id, mapping.provider_account_id)
            ] = mapping
            if mapping.provider_account_id is not None:
                self._by_provider_tx.setdefault(
                    (mapping.provider, mapping.provider_payment_id, None), mapping
                )
            if mapping.provider_order_id:
                self._by_provider_tx[
                    (mapping.provider, mapping.provider_order_id, mapping.provider_account_id)
                ] = mapping
                if mapping.provider_account_id is not None:
                    self._by_provider_tx.setdefault(
                        (mapping.provider, mapping.provider_order_id, None), mapping
                    )
            self._by_attempt[(mapping.tenant_id, mapping.attempt_id)] = mapping

    def find_by_provider_transaction(
        self,
        provider: str,
        provider_transaction_id: str,
        provider_account_id: str | None = None,
    ) -> ProviderTransactionMapping | None:
        matches = self.find_all_by_provider_transaction(
            provider, provider_transaction_id, provider_account_id
        )
        return matches[0] if matches else None

    def find_all_by_provider_transaction(
        self,
        provider: str,
        provider_transaction_id: str,
        provider_account_id: str | None = None,
    ) -> list[ProviderTransactionMapping]:
        if not provider or not provider.strip():
            raise ValueError("provider must not be empty")
        with self._lock:
            results: list[ProviderTransactionMapping] = []
            seen_attempts: set[tuple[str, str]] = set()
            for mapping in self._by_id.values():
                if mapping.provider != provider:
                    continue
                if (
                    provider_account_id is not None
                    and mapping.provider_account_id is not None
                    and mapping.provider_account_id != ""
                    and mapping.provider_account_id != provider_account_id
                ):
                    continue
                if mapping.provider_payment_id == provider_transaction_id or (
                    mapping.provider_order_id
                    and mapping.provider_order_id == provider_transaction_id
                ):
                    key = (mapping.tenant_id, mapping.attempt_id)
                    if key not in seen_attempts:
                        seen_attempts.add(key)
                        results.append(mapping)
            return results

    def find_by_attempt_id(
        self,
        tenant_id: str,
        attempt_id: str,
    ) -> ProviderTransactionMapping | None:
        with self._lock:
            return self._by_attempt.get((tenant_id, attempt_id))


class InMemoryProviderWebhookEventRepository(ProviderWebhookEventRepository):
    """Thread-safe in-memory store for ProviderWebhookEvents (§42, §61, AP-003)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._by_id: dict[str, ProviderWebhookEvent] = {}
        # (provider, provider_account_id, event_id) -> ProviderWebhookEvent
        self._by_provider_event: dict[tuple[str, str, str], ProviderWebhookEvent] = {}

    def get(self, event_pk: str) -> ProviderWebhookEvent | None:
        with self._lock:
            return self._by_id.get(event_pk)

    def find_by_provider_event(
        self,
        provider: str,
        event_id: str,
        provider_account_id: str = "",
    ) -> ProviderWebhookEvent | None:
        acc_id = provider_account_id or ""
        with self._lock:
            match = self._by_provider_event.get((provider, acc_id, event_id))
            if match is not None:
                return match
            if not acc_id:
                for (p, _, e), event in self._by_provider_event.items():
                    if p == provider and e == event_id:
                        return event
            return None

    def save(self, event: ProviderWebhookEvent) -> None:
        with self._lock:
            acc_id = event.provider_account_id or ""
            self._by_id[event.id] = event
            self._by_provider_event[(event.provider, acc_id, event.event_id)] = event

    def claim_event(
        self,
        provider: str | ProviderWebhookEvent,
        provider_account_id: str = "",
        event_id: str = "",
        payload_hash: str | None = None,
        *,
        event_type: str | None = None,
        trace_id: str | None = None,
        delivery_id: str | None = None,
        replay_identity_version: int = 1,
    ) -> tuple[ProviderWebhookEvent, bool]:
        with self._lock:
            if isinstance(provider, ProviderWebhookEvent):
                ev = provider
                prov = ev.provider
                acc_id = ev.provider_account_id or ""
                evt_id = ev.event_id
            else:
                prov = provider
                acc_id = provider_account_id or ""
                evt_id = event_id
                ev = ProviderWebhookEvent(
                    id=f"pwe_{uuid.uuid4().hex[:12]}",
                    provider=prov,
                    provider_account_id=acc_id,
                    event_id=evt_id,
                    status=WebhookEventStatus.PROCESSING,
                    payload_hash=payload_hash,
                    event_type=event_type,
                    trace_id=trace_id,
                    delivery_id=delivery_id,
                    replay_identity_version=replay_identity_version,
                )

            key = (prov, acc_id, evt_id)
            existing = self._by_provider_event.get(key)
            if existing is not None:
                if existing.status == WebhookEventStatus.FAILED and (
                    existing.last_error_code in TRANSIENT_WEBHOOK_ERROR_CODES
                    or existing.last_error_code == "TEMPORARY_FAILURE"
                ):
                    retried = existing.mark_processing()
                    self._by_id[retried.id] = retried
                    self._by_provider_event[key] = retried
                    return retried, True
                return existing, False

            if not acc_id:
                for (p, cand_acc, e), candidate in self._by_provider_event.items():
                    if p == prov and e == evt_id:
                        if candidate.status == WebhookEventStatus.FAILED and (
                            candidate.last_error_code in TRANSIENT_WEBHOOK_ERROR_CODES
                            or candidate.last_error_code == "TEMPORARY_FAILURE"
                        ):
                            retried = candidate.mark_processing()
                            self._by_id[retried.id] = retried
                            self._by_provider_event[(p, cand_acc, e)] = retried
                            return retried, True
                        return candidate, False

            self._by_id[ev.id] = ev
            self._by_provider_event[key] = ev
            return ev, True

    def mark_processed(
        self,
        provider: str,
        event_id: str,
        entity_reference: str | None = None,
        provider_account_id: str = "",
    ) -> ProviderWebhookEvent | None:
        with self._lock:
            event = self.find_by_provider_event(provider, event_id, provider_account_id)
            if event is None:
                return None
            updated = event.mark_processed(entity_reference)
            self._by_id[updated.id] = updated
            acc_id = updated.provider_account_id or ""
            self._by_provider_event[(updated.provider, acc_id, updated.event_id)] = updated
            return updated

    def mark_failed(
        self,
        provider: str,
        event_id: str,
        error_code: str,
        provider_account_id: str = "",
    ) -> ProviderWebhookEvent | None:
        with self._lock:
            event = self.find_by_provider_event(provider, event_id, provider_account_id)
            if event is None:
                return None
            updated = event.mark_failed(error_code)
            self._by_id[updated.id] = updated
            acc_id = updated.provider_account_id or ""
            self._by_provider_event[(updated.provider, acc_id, updated.event_id)] = updated
            return updated

    def mark_quarantined(
        self,
        provider: str,
        event_id: str,
        reason_code: str,
        provider_account_id: str = "",
    ) -> ProviderWebhookEvent | None:
        with self._lock:
            event = self.find_by_provider_event(provider, event_id, provider_account_id)
            if event is None:
                return None
            updated = event.mark_quarantined(reason_code)
            self._by_id[updated.id] = updated
            acc_id = updated.provider_account_id or ""
            self._by_provider_event[(updated.provider, acc_id, updated.event_id)] = updated
            return updated
