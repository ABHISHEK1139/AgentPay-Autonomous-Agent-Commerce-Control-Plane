"""Payment and webhook reconciliation service (§43, §61).

On timeout the platform queries the provider for authoritative status instead of blindly
retrying a charge. Verified webhook settlements persist the observed payment, order, refund,
inventory, and audit outcomes within the available settlement boundary.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from copy import copy
from dataclasses import replace
from datetime import UTC, datetime
from math import isfinite
from typing import Any

from agentpay.application.ports.audit_port import AuditLedger
from agentpay.application.ports.commerce_port import CartRepository, InventoryRepository
from agentpay.application.ports.daily_spend_port import DailySpendLedger
from agentpay.application.ports.payment_port import (
    IdempotencyStore,
    OrderRepository,
    PaymentProvider,
    PaymentRepository,
    ProviderTransactionMappingRepository,
    ProviderWebhookEventRepository,
    RefundRepository,
)
from agentpay.application.services.daily_spend_service import LocalDailySpendLedger
from agentpay.domain.audit import AuditEventType
from agentpay.domain.cart import CartStatus
from agentpay.domain.errors import CrossTenantAccessError, InvalidPaymentError
from agentpay.domain.execution_ownership import ExecutionPhase
from agentpay.domain.payments import (
    Order,
    OrderStatus,
    PaymentAttempt,
    PaymentStatus,
    Refund,
)


class PaymentReconciler:
    """Resolve UNKNOWN payment attempts by querying the provider (§43) and ingest webhooks (§61)."""

    def __init__(
        self,
        payment_provider: PaymentProvider,
        payment_repo: PaymentRepository,
        order_repo: OrderRepository | None = None,
        inventory_repo: InventoryRepository | None = None,
        audit_ledger: AuditLedger | None = None,
        provider_mapping_repo: ProviderTransactionMappingRepository | None = None,
        webhook_event_repo: ProviderWebhookEventRepository | None = None,
        refund_repo: RefundRepository | None = None,
        cart_repo: CartRepository | None = None,
        daily_spend_ledger: DailySpendLedger | None = None,
        idempotency_store: IdempotencyStore | None = None,
    ) -> None:
        self._provider = payment_provider
        self._repo = payment_repo
        self._payment_repo = payment_repo
        self._order_repo = order_repo
        self._inventory_repo = inventory_repo
        self._audit_ledger = audit_ledger
        self._provider_mapping_repo = provider_mapping_repo
        self._webhook_event_repo = webhook_event_repo
        self._refund_repo = refund_repo
        self._cart_repo = cart_repo
        self._daily_spend_ledger = daily_spend_ledger or LocalDailySpendLedger()
        self._idempotency_store = idempotency_store
        self._in_settlement = False

    @contextmanager
    def _settlement_scope(self, tenant_id: str, attempt_id: str) -> Iterator[PaymentReconciler]:
        with self._daily_spend_ledger.settlement_scope(tenant_id, attempt_id) as scope:
            scoped = copy(self)
            scoped._in_settlement = True
            if scope is not None:
                scoped._daily_spend_ledger = scope.ledger
                scoped._repo = scope.payment_repo
                scoped._payment_repo = scope.payment_repo
                scoped._order_repo = scope.order_repo if self._order_repo is not None else None
                scoped._inventory_repo = (
                    scope.inventory_repo if self._inventory_repo is not None else None
                )
                scoped._cart_repo = scope.cart_repo if self._cart_repo is not None else None
                scoped._idempotency_store = (
                    scope.idempotency_store if self._idempotency_store is not None else None
                )
                scoped._audit_ledger = (
                    scope.audit_ledger if self._audit_ledger is not None else None
                )
                scoped._refund_repo = scope.refund_repo if self._refund_repo is not None else None
                if self._provider_mapping_repo is not None and scope.provider_mapping_repo:
                    scoped._provider_mapping_repo = scope.provider_mapping_repo
                if self._webhook_event_repo is not None and scope.webhook_event_repo:
                    scoped._webhook_event_repo = scope.webhook_event_repo
            yield scoped

    def _settle_order_group(
        self,
        attempt: PaymentAttempt,
        orders: list[Order],
        actor: str,
        trace_id: str | None = None,
    ) -> list[Order]:
        """Apply one terminal lifecycle to every linked order and its retained resources."""
        captured = attempt.status is PaymentStatus.CAPTURED
        authorized = attempt.status is PaymentStatus.AUTHORIZED
        successful = captured or authorized
        failed = attempt.status in (PaymentStatus.FAILED, PaymentStatus.DECLINED)
        if not successful and not failed:
            return orders
        settled: list[Order] = []
        for order in orders:
            if order.status is OrderStatus.PENDING_PAYMENT and self._order_repo is not None:
                if successful:
                    order = order.confirm(attempt.attempt_id)
                else:
                    if self._inventory_repo is not None:
                        self._inventory_repo.release_once(
                            attempt.tenant_id,
                            order.variant_id,
                            order.quantity,
                            operation_id=f"failure:{attempt.attempt_id}:{order.order_id}",
                        )
                    order = order.cancel(reason=attempt.failure_reason or "Payment failed")
                self._order_repo.save(attempt.tenant_id, order)
                if failed and self._audit_ledger is not None:
                    self._audit_ledger.record_event(
                        event_type=AuditEventType.ORDER_CANCELLED,
                        action_id=attempt.intent_id,
                        tenant_id=attempt.tenant_id,
                        actor=actor,
                        data={"order_id": order.order_id, "reason": order.cancellation_reason},
                        agent_id=order.agent_id,
                        trace_id=trace_id,
                    )
            settled.append(order)

        allocation = self._daily_spend_ledger.find_by_payment(attempt.tenant_id, attempt.attempt_id)
        if failed and allocation is not None:
            self._daily_spend_ledger.release_allocation(attempt.tenant_id, allocation.allocation_id)

        record = (
            self._idempotency_store.get(attempt.tenant_id, attempt.idempotency_key)
            if self._idempotency_store is not None
            else None
        )
        cart_id = allocation.cart_id if allocation is not None else None
        if not cart_id and record is not None and record.operation_type == "cart_checkout":
            raw_cart_id = record.result_data.get("cart_id")
            cart_id = str(raw_cart_id) if raw_cart_id else None
        execution = (
            self._idempotency_store.get_execution(attempt.tenant_id, attempt.idempotency_key)
            if self._idempotency_store is not None
            else None
        )
        execution_matches_payment = (
            execution is not None
            and execution.tenant_id == attempt.tenant_id
            and execution.key == attempt.idempotency_key
            and execution.payment_attempt_id == attempt.attempt_id
            and execution.phase in (ExecutionPhase.DISPATCH_STARTED, ExecutionPhase.FINISHED)
        )
        if (
            cart_id
            and self._cart_repo is not None
            and execution is not None
            and execution_matches_payment
            and execution.operation_type == "cart_checkout"
            and execution.cart_id == cart_id
            and settled
            and all(
                order.tenant_id == attempt.tenant_id
                and order.payment_attempt_id == attempt.attempt_id
                and order.status is (OrderStatus.CONFIRMED if successful else OrderStatus.CANCELLED)
                for order in settled
            )
        ):
            if successful:
                self._cart_repo.mark_checked_out(
                    attempt.tenant_id, cart_id, expected_claim_id=execution.owner_token
                )
            else:
                self._cart_repo.mark_active(
                    attempt.tenant_id, cart_id, expected_claim_id=execution.owner_token
                )
        if (
            record is not None
            and self._idempotency_store is not None
            and (execution is None or execution_matches_payment)
        ):
            self._idempotency_store.save(
                attempt.tenant_id,
                replace(
                    record,
                    result_data={
                        **record.result_data,
                        "status": "COMPLETED" if successful else "FAILED",
                    },
                ),
                owner_token=execution.owner_token if execution is not None else None,
            )
        return settled

    def _order_list_for_attempt(self, tenant_id: str, attempt_id: str) -> list[Order]:
        if self._order_repo is None:
            return []
        return self._order_repo.find_all_by_payment_attempt(tenant_id, attempt_id)

    def _settle_refunded_orders(self, tenant_id: str, orders: list[Order]) -> list[Order]:
        """Complete linked order compensation, retaining a retry marker on release failure."""
        if self._order_repo is None:
            return orders
        settled: list[Order] = []
        for order in orders:
            if order.status is not OrderStatus.CONFIRMED:
                settled.append(order)
                continue
            refunded = replace(order, status=OrderStatus.REFUNDED)
            if self._inventory_repo is not None:
                self._inventory_repo.release_once(
                    tenant_id,
                    order.variant_id,
                    order.quantity,
                    operation_id=f"refund:{order.payment_attempt_id}:{order.order_id}",
                )
            self._order_repo.save(tenant_id, refunded)
            settled.append(refunded)
        return settled

    @staticmethod
    def _legacy_refund_inventory_details(
        payload: dict[str, Any], data_dict: dict[str, Any]
    ) -> tuple[str, int] | None:
        """Validate the legacy variant/quantity compensation when no order exists."""
        raw_variant_id = payload.get("variant_id") or data_dict.get("variant_id")
        if raw_variant_id is None or raw_variant_id == "":
            return None
        if not isinstance(raw_variant_id, str) or not raw_variant_id.strip():
            raise InvalidPaymentError("Refund inventory variant_id is invalid")
        quantity = payload.get("quantity")
        if quantity is None:
            quantity = data_dict.get("quantity")
        if quantity is None:
            quantity = 1
        if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity <= 0:
            raise InvalidPaymentError("Refund inventory quantity must be a positive integer")
        return raw_variant_id.strip(), quantity

    def _recover_recorded_refund(
        self,
        attempt: PaymentAttempt,
        orders: list[Order],
        refund: Refund,
        trace_id: str | None,
        fallback_inventory: tuple[str, int] | None = None,
    ) -> dict[str, Any]:
        """A refund record proves the amount, not completion of order or audit writes."""
        if self._refund_repo is None:
            raise InvalidPaymentError("Refund recovery requires refund history")
        history = self._refund_repo.list_for_payment_attempt(attempt.tenant_id, attempt.attempt_id)
        if any(record.amount.currency != attempt.amount.currency for record in history):
            raise InvalidPaymentError("Recorded refund currency does not match payment")
        total_minor = sum(record.amount.minor_units for record in history)
        if not 0 < total_minor <= attempt.amount.minor_units:
            raise InvalidPaymentError("Recorded refund history is inconsistent with payment")
        status = (
            PaymentStatus.REFUNDED
            if total_minor == attempt.amount.minor_units
            else PaymentStatus.PARTIALLY_REFUNDED
        )
        if attempt.status is not status:
            attempt = attempt.transition_to(status)
            self._repo.save(attempt.tenant_id, attempt)
        if status is PaymentStatus.REFUNDED:
            if orders:
                orders = self._settle_refunded_orders(attempt.tenant_id, orders)
            elif self._inventory_repo is not None and fallback_inventory is not None:
                variant_id, quantity = fallback_inventory
                self._inventory_repo.release_once(
                    attempt.tenant_id,
                    variant_id,
                    quantity,
                    operation_id=(f"refund:{attempt.attempt_id}:{refund.refund_id}:{variant_id}"),
                )
        order = orders[0] if orders else None
        if self._audit_ledger is not None:
            self._audit_ledger.record_event(
                event_type=AuditEventType.PAYMENT_REFUNDED,
                action_id=attempt.intent_id,
                tenant_id=attempt.tenant_id,
                actor="provider_webhook",
                data={
                    "attempt_id": attempt.attempt_id,
                    "refund_id": refund.refund_id,
                    "amount_minor": refund.amount.minor_units,
                    "reason": refund.reason,
                    "order_id": order.order_id if order else None,
                    "status": status.value,
                    "is_replay": True,
                },
                agent_id=order.agent_id if order else None,
                trace_id=trace_id,
            )
        return {
            "status": "PROCESSED",
            "event_type": "payment.refunded",
            "attempt_id": attempt.attempt_id,
            "payment_status": status.value,
            "order_id": order.order_id if order else None,
            "order_status": order.status.value if order else None,
            "refund_id": refund.refund_id,
            "is_replay": True,
        }

    @staticmethod
    def _validate_refreshed(stored: PaymentAttempt, refreshed: PaymentAttempt) -> None:
        if (
            refreshed.attempt_id != stored.attempt_id
            or refreshed.tenant_id != stored.tenant_id
            or refreshed.intent_id != stored.intent_id
            or refreshed.amount != stored.amount
            or refreshed.idempotency_key != stored.idempotency_key
            or refreshed.provider != stored.provider
        ):
            raise InvalidPaymentError("Provider returned a mismatched payment identity or amount")

    @staticmethod
    def _validate_webhook_money(
        attempt: PaymentAttempt,
        payload: dict[str, Any],
        data_dict: dict[str, Any],
        event_name: str,
    ) -> None:
        amount_raw: Any = None
        for candidate in (
            payload.get("amount_minor"),
            data_dict.get("amount_minor"),
            payload.get("amount"),
            data_dict.get("amount"),
        ):
            if candidate is not None:
                amount_raw = candidate
                break
        currency_raw = payload.get("currency") or data_dict.get("currency")
        if isinstance(amount_raw, dict):
            currency_raw = currency_raw or amount_raw.get("currency")
            amount_raw = amount_raw.get("minor_units")
        if isinstance(amount_raw, bool) or not isinstance(amount_raw, int) or amount_raw <= 0:
            raise InvalidPaymentError(f"Webhook {event_name} amount is missing or invalid")
        if amount_raw != attempt.amount.minor_units:
            raise InvalidPaymentError(
                f"Webhook {event_name} amount {amount_raw} does not match "
                f"expected amount {attempt.amount.minor_units}"
            )
        if not isinstance(currency_raw, str) or not currency_raw.strip():
            raise InvalidPaymentError(f"Webhook {event_name} currency is missing or invalid")
        if currency_raw.strip().upper() != attempt.amount.currency:
            raise InvalidPaymentError(
                f"Webhook {event_name} currency '{currency_raw}' does not match "
                f"expected currency '{attempt.amount.currency}'"
            )

    def reconcile_stale_checkout_claim(
        self,
        tenant_id: str,
        cart_id: str,
        ttl_seconds: float = 300.0,
        now: datetime | None = None,
        *,
        execution_key: str | None = None,
    ) -> bool:
        """Cancel untouched execution ownership before releasing its stale cart (ADR-0033).

        Missing durable identity and any possibly started effects remain closed. The
        cancellation CAS also covers crashes before cart acquisition; guarded cart
        acquisition atomically rejects cancelled/retired owners. Retry CANCELLED
        ownership after interruption and retire it only after re-reading that its
        cart claim is gone.
        Returns whether this call released a cart claim.
        """
        if (
            self._cart_repo is None
            or self._idempotency_store is None
            or not execution_key
            or not isfinite(ttl_seconds)
            or ttl_seconds < 0
        ):
            return False

        execution = self._idempotency_store.get_execution(tenant_id, execution_key)
        if (
            execution is None
            or execution.tenant_id != tenant_id
            or execution.key != execution_key
            or execution.operation_type != "cart_checkout"
            or execution.cart_id != cart_id
            or execution.phase not in (ExecutionPhase.CLAIMED, ExecutionPhase.CANCELLED)
            or execution.payment_attempt_id is not None
        ):
            return False

        if execution.phase is ExecutionPhase.CLAIMED:
            now_dt = now or datetime.now(UTC)
            if now_dt.tzinfo is None:
                now_dt = now_dt.replace(tzinfo=UTC)
            if (now_dt - execution.updated_at).total_seconds() <= ttl_seconds:
                return False
            cart = self._cart_repo.get(tenant_id, cart_id)
            if cart is not None and cart.status is CartStatus.PROCESSING:
                if not cart.checkout_claim_id:
                    return False
                if cart.checkout_claim_id == execution.owner_token:
                    if cart.checkout_claimed_at is None:
                        return False
                    claimed_at = (
                        cart.checkout_claimed_at
                        if cart.checkout_claimed_at.tzinfo is not None
                        else cart.checkout_claimed_at.replace(tzinfo=UTC)
                    )
                    if (now_dt - claimed_at).total_seconds() <= ttl_seconds:
                        return False
            if not self._idempotency_store.cancel_execution(
                tenant_id, execution_key, execution.owner_token
            ):
                return False

        # Guarded acquisition cannot win after cancellation. Clean up an already
        # acquired claim, fencing every release so another checkout remains untouched.
        cart = self._cart_repo.get(tenant_id, cart_id)
        released = False
        if (
            cart is not None
            and cart.status is CartStatus.PROCESSING
            and cart.checkout_claim_id == execution.owner_token
        ):
            released = self._cart_repo.mark_active(
                tenant_id, cart_id, expected_claim_id=execution.owner_token
            )
        cart = self._cart_repo.get(tenant_id, cart_id)
        if (
            cart is not None
            and cart.status is CartStatus.PROCESSING
            and cart.checkout_claim_id == execution.owner_token
        ):
            return released
        self._idempotency_store.finish_execution(tenant_id, execution_key, execution.owner_token)
        return released

    def reconcile_unknown_payment(
        self, tenant_id: str, attempt_id: str, *, poll_deadline: datetime | None = None
    ) -> PaymentAttempt:
        """Observe unresolved attempts and settle verified results without moving money (§43)."""
        stored = self._repo.get(tenant_id, attempt_id)
        if stored is None:
            raise InvalidPaymentError(
                f"Payment attempt '{attempt_id}' not found in tenant '{tenant_id}'"
            )
        if stored.tenant_id != tenant_id:
            raise CrossTenantAccessError(
                f"Payment attempt tenant '{stored.tenant_id}' does not match context '{tenant_id}'"
            )
        unresolved = (
            PaymentStatus.CREATED,
            PaymentStatus.PENDING,
            PaymentStatus.UNKNOWN,
            PaymentStatus.AUTHORIZED,
        )
        refreshed = stored
        if stored.status in unresolved:
            provider_reconcile = getattr(self._provider, "reconcile_timeout", None)
            if stored.status is PaymentStatus.UNKNOWN and callable(provider_reconcile):
                self._check_poll_deadline(poll_deadline)
                refreshed = provider_reconcile(tenant_id, attempt_id)
            else:
                register_provider_id = getattr(self._provider, "register_provider_payment_id", None)
                if stored.provider_payment_id and callable(register_provider_id):
                    register_provider_id(attempt_id, stored.provider_payment_id)
                self._check_poll_deadline(poll_deadline)
                refreshed = self._provider.get_payment(tenant_id, attempt_id)
            self._validate_refreshed(stored, refreshed)

        # Provider I/O happens outside the transaction. Re-read after locking so a
        # concurrent webhook cannot be overwritten by an older polling response.
        with self._settlement_scope(tenant_id, attempt_id) as scoped:
            current = scoped._repo.get(tenant_id, attempt_id)
            if current is None or current.tenant_id != tenant_id:
                raise InvalidPaymentError("Stored payment changed during reconciliation")
            scoped._validate_refreshed(stored, current)
            if current.status in unresolved:
                if (
                    not current.can_transition_to(refreshed.status)
                    and refreshed.status in unresolved
                ):
                    updated = current  # An unresolved observation cannot downgrade known progress.
                else:
                    updated = current.transition_to(
                        refreshed.status,
                        failure_reason=refreshed.failure_reason,
                        provider_payment_id=refreshed.provider_payment_id,
                        updated_at=refreshed.updated_at,
                    )
                    scoped._repo.save(tenant_id, updated)
            else:
                updated = current
            scoped._settle_order_group(
                updated, scoped._order_list_for_attempt(tenant_id, attempt_id), "payment_reconciler"
            )
            return updated

    @staticmethod
    def _check_poll_deadline(deadline: datetime | None) -> None:
        if deadline is not None and deadline <= datetime.now(UTC):
            raise TimeoutError("Reconciliation retry lease expired before provider polling")

    def reconcile_timeout(
        self, attempt: PaymentAttempt, *, poll_deadline: datetime | None = None
    ) -> PaymentAttempt:
        """Resolve a timeout attempt by querying the provider for BackgroundWorker compatibility (§43, §104)."""
        return self.reconcile_unknown_payment(
            attempt.tenant_id, attempt.attempt_id, poll_deadline=poll_deadline
        )

    def reconcile_webhook_event(
        self,
        tenant_id: str,
        event_type: str,
        payload: dict[str, Any],
        trace_id: str | None = None,
    ) -> dict[str, Any]:
        """Reconcile asynchronous payment events from external provider webhooks (§61).

        Supports:
        - payment.captured: confirms payment attempt & associated order, logs audit.
        - payment.failed: marks attempt failed, cancels order, compensation-releases inventory, logs audit.
        - payment.refunded: marks attempt refunded, creates Refund, compensation-restocks inventory, logs audit.
        """
        effective_trace_id = trace_id.strip() if (trace_id and trace_id.strip()) else None
        raw_data = payload.get("data")
        data_dict: dict[str, Any] = raw_data if isinstance(raw_data, dict) else {}
        provider = str(payload.get("provider") or "").strip().lower()
        if not provider and self._provider is not None:
            cname = type(self._provider).__name__.lower()
            if "mock" in cname:
                provider = "mock"
            elif "razorpay" in cname:
                provider = "razorpay"
            elif "stripe" in cname:
                provider = "stripe"

        # Candidate transaction IDs
        prov_tx_id = str(
            payload.get("provider_payment_id")
            or data_dict.get("provider_payment_id")
            or payload.get("id")
            or data_dict.get("id")
            or ""
        ).strip()
        candidate_attempt_id = str(
            payload.get("attempt_id")
            or payload.get("payment_id")
            or data_dict.get("attempt_id")
            or data_dict.get("payment_id")
            or ""
        ).strip()
        provider_account_id = (
            str(payload.get("account_id") or data_dict.get("account_id") or "").strip() or None
        )

        effective_tenant = tenant_id.strip() if tenant_id else ""
        effective_attempt_id = candidate_attempt_id

        # 1. Resolve tenant & attempt strictly from stored mapping (§39, §41, §49)
        mapping = None
        if self._provider_mapping_repo is not None:
            if prov_tx_id:
                mapping = self._provider_mapping_repo.find_by_provider_transaction(
                    provider=provider,
                    provider_transaction_id=prov_tx_id,
                    provider_account_id=provider_account_id,
                )
            if mapping is None and candidate_attempt_id:
                mapping = self._provider_mapping_repo.find_by_provider_transaction(
                    provider=provider,
                    provider_transaction_id=candidate_attempt_id,
                    provider_account_id=provider_account_id,
                )
            if mapping is None and effective_tenant and candidate_attempt_id:
                mapping = self._provider_mapping_repo.find_by_attempt_id(
                    tenant_id=effective_tenant,
                    attempt_id=candidate_attempt_id,
                )

        if mapping is not None:
            if effective_tenant and effective_tenant != mapping.tenant_id:
                raise CrossTenantAccessError(
                    f"Caller asserted tenant '{effective_tenant}' does not match mapped tenant '{mapping.tenant_id}'"
                )
            effective_tenant = mapping.tenant_id
            effective_attempt_id = mapping.attempt_id
        elif self._provider_mapping_repo is not None:
            # Unmapped in configured mapping repo: fail-closed quarantine (§41, §49, AP-001)
            if self._audit_ledger is not None:
                self._audit_ledger.record_event(
                    event_type=AuditEventType.SECURITY_ALERT,
                    action_id=f"quarantine_{uuid.uuid4().hex[:12]}",
                    tenant_id="SYSTEM",
                    actor="webhook_quarantine",
                    data={
                        "reason": "UNRESOLVED_WEBHOOK_TRANSACTION",
                        "provider": provider,
                        "provider_payment_id": prov_tx_id or candidate_attempt_id,
                        "event_type": event_type,
                    },
                    trace_id=effective_trace_id,
                )
            return {
                "status": "QUARANTINED",
                "reason": "UNRESOLVED_WEBHOOK_TRANSACTION",
                "provider": provider,
                "provider_payment_id": prov_tx_id or candidate_attempt_id,
            }
        elif not effective_tenant:
            # Unauthenticated without mapping repo: fail-closed quarantine (§41, §49, AP-001)
            if self._audit_ledger is not None:
                self._audit_ledger.record_event(
                    event_type=AuditEventType.SECURITY_ALERT,
                    action_id=f"quarantine_{uuid.uuid4().hex[:12]}",
                    tenant_id="SYSTEM",
                    actor="webhook_quarantine",
                    data={
                        "reason": "UNRESOLVED_WEBHOOK_TRANSACTION",
                        "provider": provider,
                        "provider_payment_id": prov_tx_id or candidate_attempt_id,
                        "event_type": event_type,
                    },
                    trace_id=effective_trace_id,
                )
            return {
                "status": "QUARANTINED",
                "reason": "UNRESOLVED_WEBHOOK_TRANSACTION",
                "provider": provider,
                "provider_payment_id": prov_tx_id or candidate_attempt_id,
            }

        if not effective_attempt_id:
            raise InvalidPaymentError("Missing attempt_id or payment_id in webhook payload")

        if not self._in_settlement:
            with self._settlement_scope(effective_tenant, effective_attempt_id) as scoped:
                claim_info = payload.get("_webhook_claim")
                event_repo = scoped._webhook_event_repo
                event_pk = ""
                attempt_count: int | None = None
                payload_hash: str | None = None
                if isinstance(claim_info, dict):
                    event_pk = str(claim_info.get("event_pk") or "")
                    raw_attempt_count = claim_info.get("attempt_count")
                    payload_hash_value = claim_info.get("payload_hash")
                    payload_hash = (
                        payload_hash_value if isinstance(payload_hash_value, str) else None
                    )
                    if (
                        event_repo is None
                        or not event_pk
                        or type(raw_attempt_count) is not int
                        or not event_repo.claim_for_reconciliation(
                            event_pk, raw_attempt_count, payload_hash
                        )
                    ):
                        return {"status": "DUPLICATE", "attempt_id": effective_attempt_id}
                    attempt_count = raw_attempt_count

                result = scoped.reconcile_webhook_event(
                    effective_tenant, event_type, payload, trace_id=effective_trace_id
                )
                if isinstance(claim_info, dict):
                    if event_repo is None or attempt_count is None:
                        raise InvalidPaymentError("Webhook reconciliation claim is incomplete")
                    reason = (
                        str(result.get("reason") or "RECONCILIATION_QUARANTINED")
                        if result.get("status") == "QUARANTINED"
                        else None
                    )
                    entity_reference = str(
                        result.get("attempt_id") or result.get("order_id") or effective_attempt_id
                    )
                    if not event_repo.finalize_reconciliation(
                        event_pk,
                        attempt_count,
                        payload_hash,
                        entity_reference,
                        quarantine_reason=reason,
                    ):
                        raise RuntimeError("Webhook claim changed during payment settlement")
                return result

        attempt = self._repo.get(effective_tenant, effective_attempt_id)
        if attempt is None:
            raise InvalidPaymentError(
                f"Payment attempt '{effective_attempt_id}' not found in tenant '{effective_tenant}'"
            )
        if attempt.tenant_id != effective_tenant:
            raise CrossTenantAccessError(
                f"Payment attempt tenant '{attempt.tenant_id}' does not match context '{effective_tenant}'"
            )

        # Provider webhooks are financial evidence, so an absent or mismatched
        # currency cannot drive any payment transition. Return a quarantine result
        # rather than raising: WebhookIngestionService persists that disposition and
        # acknowledges reconciliation work without causing provider retries/HTTP 500.
        currency_sensitive_events = {
            "payment.authorized",
            "payment.captured",
            "payment.failed",
            "payment.refunded",
        }
        if provider in {"razorpay", "stripe"} and event_type in currency_sensitive_events:
            currency_value: Any = payload.get("currency") or data_dict.get("currency")
            if not currency_value:
                for candidate in (payload.get("amount"), data_dict.get("amount")):
                    if isinstance(candidate, dict) and candidate.get("currency"):
                        currency_value = candidate["currency"]
                        break
            if not isinstance(currency_value, str) or not currency_value.strip():
                return {
                    "status": "QUARANTINED",
                    "reason": "MISSING_CURRENCY",
                    "provider": provider,
                    "tenant_id": effective_tenant,
                    "event_type": event_type,
                    "attempt_id": effective_attempt_id,
                    "provider_payment_id": prov_tx_id or attempt.provider_payment_id,
                }
            if currency_value.strip().upper() != attempt.amount.currency:
                return {
                    "status": "QUARANTINED",
                    "reason": "PAYMENT_CURRENCY_MISMATCH",
                    "provider": provider,
                    "tenant_id": effective_tenant,
                    "event_type": event_type,
                    "attempt_id": effective_attempt_id,
                    "provider_payment_id": prov_tx_id or attempt.provider_payment_id,
                }

        provider_payment_id = str(
            prov_tx_id or attempt.provider_payment_id or f"prov_{effective_attempt_id}"
        )
        failure_reason = str(
            payload.get("reason")
            or payload.get("failure_reason")
            or data_dict.get("reason")
            or "Payment failed via webhook notification"
        )

        # Locate associated Orders if order_repo configured
        orders: list[Order] = []
        if self._order_repo is not None:
            if hasattr(self._order_repo, "find_all_by_payment_attempt"):
                orders = self._order_repo.find_all_by_payment_attempt(
                    effective_tenant, effective_attempt_id
                )
            if not orders:
                order_id = str(
                    payload.get("order_id") or data_dict.get("order_id") or attempt.intent_id or ""
                ).strip()
                if order_id:
                    single = self._order_repo.get(effective_tenant, order_id)
                    if single is not None:
                        orders = [single]
            if not orders and hasattr(self._order_repo, "find_by_payment_attempt"):
                single = self._order_repo.find_by_payment_attempt(
                    effective_tenant, effective_attempt_id
                )
                if single is not None:
                    orders = [single]
        order: Order | None = orders[0] if orders else None

        refund: Refund | None = None

        if event_type == "payment.authorized":
            self._validate_webhook_money(attempt, payload, data_dict, "authorized")
            if attempt.status is PaymentStatus.CAPTURED:
                # Confluent out-of-order delivery (Req 22.6): authorized after captured is recorded & ignored
                return {
                    "status": "PROCESSED",
                    "tenant_id": effective_tenant,
                    "event_type": event_type,
                    "attempt_id": effective_attempt_id,
                    "payment_status": attempt.status.value,
                    "order_id": order.order_id if order else None,
                    "order_status": order.status.value if order else None,
                    "refund_id": None,
                }
            if attempt.status is PaymentStatus.AUTHORIZED:
                return {
                    "status": "PROCESSED",
                    "tenant_id": effective_tenant,
                    "event_type": event_type,
                    "attempt_id": effective_attempt_id,
                    "payment_status": attempt.status.value,
                    "order_id": order.order_id if order else None,
                    "order_status": order.status.value if order else None,
                    "refund_id": None,
                }
            if attempt.status in (
                PaymentStatus.FAILED,
                PaymentStatus.DECLINED,
                PaymentStatus.REFUNDED,
                PaymentStatus.PARTIALLY_REFUNDED,
            ):
                raise InvalidPaymentError(
                    f"Cannot authorize payment '{effective_attempt_id}' in status '{attempt.status.value}'"
                )

            updated_attempt = attempt.transition_to(
                PaymentStatus.AUTHORIZED, provider_payment_id=provider_payment_id
            )
            self._repo.save(effective_tenant, updated_attempt)
            if self._audit_ledger is not None:
                auth_evt = getattr(
                    AuditEventType, "PAYMENT_AUTHORIZED", AuditEventType.PAYMENT_CREATED
                )
                self._audit_ledger.record_event(
                    event_type=auth_evt,
                    action_id=attempt.intent_id,
                    tenant_id=effective_tenant,
                    actor="provider_webhook",
                    data={
                        "attempt_id": effective_attempt_id,
                        "provider_payment_id": provider_payment_id,
                        "status": PaymentStatus.AUTHORIZED.value,
                    },
                    agent_id=order.agent_id if order else None,
                    trace_id=effective_trace_id,
                )
            orders = self._settle_order_group(
                updated_attempt, orders, "provider_webhook", effective_trace_id
            )
            order = orders[0] if orders else None
            return {
                "status": "PROCESSED",
                "tenant_id": effective_tenant,
                "event_type": event_type,
                "attempt_id": effective_attempt_id,
                "payment_status": updated_attempt.status.value,
                "order_id": order.order_id if order else None,
                "order_status": order.status.value if order else None,
                "refund_id": None,
            }

        elif event_type == "payment.captured":
            self._validate_webhook_money(attempt, payload, data_dict, "captured")
            if attempt.status in (PaymentStatus.FAILED, PaymentStatus.DECLINED):
                raise InvalidPaymentError(
                    f"Cannot capture payment '{effective_attempt_id}' in terminal failure status '{attempt.status.value}'"
                )
            if attempt.status in (PaymentStatus.REFUNDED, PaymentStatus.PARTIALLY_REFUNDED):
                raise InvalidPaymentError(
                    f"Cannot capture payment '{effective_attempt_id}' in status '{attempt.status.value}'"
                )

            if attempt.status is PaymentStatus.CAPTURED:
                orders = self._settle_order_group(
                    attempt, orders, "provider_webhook", effective_trace_id
                )
                order = orders[0] if orders else None
                return {
                    "status": "PROCESSED",
                    "event_type": event_type,
                    "attempt_id": effective_attempt_id,
                    "payment_status": attempt.status.value,
                    "order_id": order.order_id if order else None,
                    "order_status": order.status.value if order else None,
                    "refund_id": None,
                }

            updated_attempt = attempt.transition_to(
                PaymentStatus.CAPTURED,
                provider_payment_id=provider_payment_id,
            )
            self._repo.save(effective_tenant, updated_attempt)

            orders = self._settle_order_group(
                updated_attempt, orders, "provider_webhook", effective_trace_id
            )
            order = orders[0] if orders else None

            if self._audit_ledger is not None:
                self._audit_ledger.record_event(
                    event_type=AuditEventType.PAYMENT_CAPTURED,
                    action_id=attempt.intent_id,
                    tenant_id=effective_tenant,
                    actor="provider_webhook",
                    data={
                        "attempt_id": effective_attempt_id,
                        "provider_payment_id": provider_payment_id,
                        "order_id": order.order_id if order else None,
                        "status": PaymentStatus.CAPTURED.value,
                    },
                    agent_id=order.agent_id if order else None,
                    trace_id=effective_trace_id,
                )

        elif event_type == "payment.failed":
            if attempt.status is PaymentStatus.CAPTURED:
                raise InvalidPaymentError(
                    f"Cannot fail payment '{effective_attempt_id}' in status 'CAPTURED'"
                )
            if attempt.status in (PaymentStatus.REFUNDED, PaymentStatus.PARTIALLY_REFUNDED):
                raise InvalidPaymentError(
                    f"Cannot fail payment '{effective_attempt_id}' in status '{attempt.status.value}'"
                )

            if attempt.status in (PaymentStatus.FAILED, PaymentStatus.DECLINED):
                orders = self._settle_order_group(
                    attempt, orders, "provider_webhook", effective_trace_id
                )
                order = orders[0] if orders else None
                return {
                    "status": "PROCESSED",
                    "event_type": event_type,
                    "attempt_id": effective_attempt_id,
                    "payment_status": attempt.status.value,
                    "order_id": order.order_id if order else None,
                    "order_status": order.status.value if order else None,
                    "refund_id": None,
                }

            updated_attempt = attempt.transition_to(
                PaymentStatus.FAILED,
                failure_reason=failure_reason,
            )
            self._repo.save(effective_tenant, updated_attempt)

            orders = self._settle_order_group(
                updated_attempt, orders, "provider_webhook", effective_trace_id
            )
            order = orders[0] if orders else None
            if not orders and self._inventory_repo is not None:
                # Compatibility for legacy attempts without linked orders. New executions
                # always retain pending orders, including UNKNOWN timeouts.
                variant_id = str(payload.get("variant_id") or data_dict.get("variant_id") or "")
                if variant_id:
                    qty = int(payload.get("quantity") or data_dict.get("quantity") or 1)
                    self._inventory_repo.release_once(
                        effective_tenant,
                        variant_id,
                        qty,
                        operation_id=f"failure:{effective_attempt_id}:{variant_id}",
                    )

            if self._audit_ledger is not None:
                self._audit_ledger.record_event(
                    event_type=AuditEventType.PAYMENT_FAILED,
                    action_id=attempt.intent_id,
                    tenant_id=effective_tenant,
                    actor="provider_webhook",
                    data={
                        "attempt_id": effective_attempt_id,
                        "failure_reason": failure_reason,
                        "order_id": order.order_id if order else None,
                        "status": PaymentStatus.FAILED.value,
                    },
                    agent_id=order.agent_id if order else None,
                    trace_id=effective_trace_id,
                )

        elif event_type == "payment.refunded":
            if attempt.status not in (
                PaymentStatus.CAPTURED,
                PaymentStatus.PARTIALLY_REFUNDED,
                PaymentStatus.REFUNDED,
            ):
                raise InvalidPaymentError(
                    f"Cannot refund payment '{effective_attempt_id}' in status '{attempt.status.value}'; only CAPTURED payments can be refunded"
                )

            existing_refund_id = (
                payload.get("refund_id")
                or data_dict.get("refund_id")
                or payload.get("_webhook_refund_id")
            )
            fallback_inventory = (
                self._legacy_refund_inventory_details(payload, data_dict)
                if not orders and self._inventory_repo is not None
                else None
            )
            if existing_refund_id and self._refund_repo is not None:
                prior_refund = self._refund_repo.get(effective_tenant, str(existing_refund_id))
                if prior_refund is not None:
                    if prior_refund.payment_attempt_id != effective_attempt_id:
                        raise InvalidPaymentError(
                            f"Refund '{existing_refund_id}' is already bound to a different payment attempt"
                        )
                    return self._recover_recorded_refund(
                        attempt,
                        orders,
                        prior_refund,
                        effective_trace_id,
                        fallback_inventory,
                    )

            if attempt.status is PaymentStatus.REFUNDED and self._refund_repo is None:
                return {
                    "status": "PROCESSED",
                    "event_type": event_type,
                    "attempt_id": effective_attempt_id,
                    "payment_status": attempt.status.value,
                    "order_id": order.order_id if order else None,
                    "order_status": order.status.value if order else None,
                    "refund_id": str(existing_refund_id) if existing_refund_id else None,
                    "is_replay": True,
                }

            # Validate the webhook-declared refund amount when present (§41):
            # positive minor units, same currency, never exceeding the captured
            # balance. Absent amount means a full refund (backwards compatible
            # with providers that omit it).
            refund_minor_raw: Any = None
            for candidate in (
                payload.get("amount_minor"),
                data_dict.get("amount_minor"),
                payload.get("refund_amount_minor"),
                data_dict.get("refund_amount_minor"),
            ):
                if candidate is not None:
                    refund_minor_raw = candidate
                    break
            refund_currency_raw: Any = payload.get("currency") or data_dict.get("currency")
            stripe_charge = data_dict.get("object")
            cumulative_refund_raw: Any = None
            is_stripe_charge_refunded = (
                provider == "stripe" and payload.get("type") == "charge.refunded"
            )
            if is_stripe_charge_refunded:
                if not isinstance(stripe_charge, dict):
                    raise InvalidPaymentError("Stripe charge.refunded event has no charge object")
                cumulative_refund_raw = stripe_charge.get("amount_refunded")
                if cumulative_refund_raw is None:
                    raise InvalidPaymentError(
                        "Stripe charge.refunded event is missing cumulative amount_refunded"
                    )
                refund_currency_raw = refund_currency_raw or stripe_charge.get("currency")

            prior_refunded_minor = 0
            if self._refund_repo is not None:
                prior_refunded_minor = sum(
                    refund.amount.minor_units
                    for refund in self._refund_repo.list_for_payment_attempt(
                        effective_tenant, effective_attempt_id
                    )
                )
            if prior_refunded_minor > attempt.amount.minor_units:
                raise InvalidPaymentError(
                    f"Recorded refunds of {prior_refunded_minor} "
                    f"{attempt.amount.currency} exceed captured balance "
                    f"{attempt.amount.minor_units} {attempt.amount.currency}"
                )
            if attempt.status is PaymentStatus.PARTIALLY_REFUNDED and prior_refunded_minor == 0:
                raise InvalidPaymentError(
                    "Partial refund history is unavailable; refusing to reconcile another refund"
                )

            if cumulative_refund_raw is not None:
                if (
                    isinstance(cumulative_refund_raw, bool)
                    or not isinstance(cumulative_refund_raw, int)
                    or cumulative_refund_raw <= 0
                ):
                    raise InvalidPaymentError(
                        "Stripe cumulative amount_refunded must be a positive integer"
                    )
                if self._refund_repo is None:
                    raise InvalidPaymentError(
                        "Stripe cumulative refund cannot be reconciled without refund history"
                    )
                if cumulative_refund_raw > attempt.amount.minor_units:
                    raise InvalidPaymentError(
                        f"Stripe cumulative refund {cumulative_refund_raw} "
                        f"{attempt.amount.currency} exceeds captured balance "
                        f"{attempt.amount.minor_units} {attempt.amount.currency}"
                    )
                if cumulative_refund_raw <= prior_refunded_minor:
                    # Distinct Stripe events can arrive out of order. The refund ledger
                    # proves the amount, but a prior local failure may still require
                    # payment, order, inventory, or audit recovery.
                    history = self._refund_repo.list_for_payment_attempt(
                        effective_tenant, effective_attempt_id
                    )
                    if not history:
                        raise InvalidPaymentError("Recorded refund history is unavailable")
                    return self._recover_recorded_refund(
                        attempt,
                        orders,
                        history[-1],
                        effective_trace_id,
                        fallback_inventory,
                    )
                refund_minor_raw = cumulative_refund_raw - prior_refunded_minor

            if (
                self._refund_repo is None
                and refund_minor_raw is not None
                and refund_minor_raw < attempt.amount.minor_units
            ):
                raise InvalidPaymentError("Partial refund reconciliation requires refund history")

            from agentpay.domain.money import Money as _Money

            refund_amount: _Money
            target_status: PaymentStatus
            if refund_minor_raw is not None:
                if isinstance(refund_minor_raw, bool) or not isinstance(refund_minor_raw, int):
                    raise InvalidPaymentError(
                        "Webhook refund amount_minor must be an integer "
                        f"(minor units), got {refund_minor_raw!r}"
                    )
                if refund_minor_raw <= 0:
                    raise InvalidPaymentError(
                        f"Webhook refund amount_minor must be positive, got {refund_minor_raw}"
                    )
                if cumulative_refund_raw is None and self._refund_repo is not None:
                    prior_refunded_minor = sum(
                        refund.amount.minor_units
                        for refund in self._refund_repo.list_for_payment_attempt(
                            effective_tenant, effective_attempt_id
                        )
                    )
                if prior_refunded_minor + refund_minor_raw > attempt.amount.minor_units:
                    raise InvalidPaymentError(
                        f"Cumulative webhook refunds of {prior_refunded_minor + refund_minor_raw} "
                        f"{attempt.amount.currency} exceed captured balance {attempt.amount.minor_units} "
                        f"{attempt.amount.currency}"
                    )
                if refund_currency_raw is not None and str(refund_currency_raw).upper() != (
                    attempt.amount.currency
                ):
                    raise InvalidPaymentError(
                        f"Webhook refund currency '{refund_currency_raw}' does not match "
                        f"captured currency '{attempt.amount.currency}'"
                    )
                refund_amount = _Money(
                    minor_units=refund_minor_raw, currency=attempt.amount.currency
                )
                cumulative_refunded_minor = prior_refunded_minor + refund_minor_raw
                target_status = (
                    PaymentStatus.REFUNDED
                    if cumulative_refunded_minor == attempt.amount.minor_units
                    else PaymentStatus.PARTIALLY_REFUNDED
                )
            else:
                if prior_refunded_minor > 0:
                    raise InvalidPaymentError(
                        "Webhook refund amount is missing after an earlier partial refund"
                    )
                refund_amount = attempt.amount
                target_status = PaymentStatus.REFUNDED

            updated_attempt = attempt.transition_to(target_status)
            self._repo.save(effective_tenant, updated_attempt)

            refund_id = str(
                payload.get("refund_id")
                or data_dict.get("refund_id")
                or payload.get("_webhook_refund_id")
                or f"ref_{uuid.uuid4().hex[:12]}"
            )
            refund_reason = str(
                payload.get("reason") or data_dict.get("reason") or "Payment refunded via webhook"
            )
            refund = Refund(
                refund_id=refund_id,
                payment_attempt_id=effective_attempt_id,
                tenant_id=effective_tenant,
                amount=refund_amount,
                reason=refund_reason,
            )

            if self._refund_repo is not None:
                try:
                    self._refund_repo.save(effective_tenant, refund)
                except Exception:
                    # In-memory/nontransactional repository compositions cannot
                    # atomically roll back the payment write above. Restore its
                    # prior state so a retry starts from a coherent snapshot; the
                    # SQL settlement scope will roll the flush back with the error.
                    try:
                        self._repo.save(effective_tenant, attempt)
                    except Exception as recovery_error:
                        raise InvalidPaymentError(
                            "Refund persistence failed and payment state could not be restored"
                        ) from recovery_error
                    raise

            # SAGA restock if applicable. A partial payment refund does not
            # cancel the order or restock inventory; only a full REFUNDED does.
            if orders and self._order_repo is not None and target_status is PaymentStatus.REFUNDED:
                orders = self._settle_refunded_orders(effective_tenant, orders)
                order = orders[0] if orders else None
            elif self._inventory_repo is not None and target_status is PaymentStatus.REFUNDED:
                if fallback_inventory is not None:
                    variant_id, quantity = fallback_inventory
                    self._inventory_repo.release_once(
                        effective_tenant,
                        variant_id,
                        quantity,
                        operation_id=(
                            f"refund:{effective_attempt_id}:{refund.refund_id}:{variant_id}"
                        ),
                    )

            if self._audit_ledger is not None:
                self._audit_ledger.record_event(
                    event_type=AuditEventType.PAYMENT_REFUNDED,
                    action_id=attempt.intent_id,
                    tenant_id=effective_tenant,
                    actor="provider_webhook",
                    data={
                        "attempt_id": effective_attempt_id,
                        "refund_id": refund.refund_id,
                        "amount_minor": refund.amount.minor_units,
                        "reason": refund.reason,
                        "order_id": order.order_id if order else None,
                        "status": target_status.value,
                    },
                    agent_id=order.agent_id if order else None,
                    trace_id=effective_trace_id,
                )

        elif event_type == "payment.disputed":
            return {
                "status": "PROCESSED",
                "tenant_id": effective_tenant,
                "event_type": event_type,
                "attempt_id": effective_attempt_id,
                "payment_status": attempt.status.value,
                "order_id": order.order_id if order else None,
                "order_status": order.status.value if order else None,
                "refund_id": None,
            }

        else:
            raise InvalidPaymentError(f"Unsupported webhook event type '{event_type}'")

        return {
            "status": "PROCESSED",
            "tenant_id": effective_tenant,
            "event_type": event_type,
            "attempt_id": effective_attempt_id,
            "payment_status": updated_attempt.status.value,
            "order_id": order.order_id if order else None,
            "order_status": order.status.value if order else None,
            "refund_id": refund.refund_id if refund else None,
        }
