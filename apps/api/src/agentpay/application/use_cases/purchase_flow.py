"""Canonical Purchase Orchestrator use case (§6, §74).

Coordinates the canonical 12-step vertical slice flow:
1. ActionRequest receipt & Idempotency verification (§42)
2. Agent Identity & Authorization validation (§15, §16)
3. Catalog lookup, Evidence Provenance & Conflict Detection (§32, §33)
4. Decision Intelligence / JEV advisory risk assessment (§28)
5. Deterministic Spending Policy evaluation (§18, §19)
6. Human Approval creation / binding gating (§20)
7. Inventory atomic reservation (§44)
8. Payment execution & state tracking (§39, §41)
9. Order creation & confirmation (§41)
10. Saga compensation rollback on downstream failure (§44)
11. Tamper-evident Audit Ledger event emission at each milestone (§45)
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import threading
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any

from agentpay.application.ports.approval_port import (
    ApprovalRepository,
    DecisionEngine,
)
from agentpay.application.ports.audit_port import AuditLedger
from agentpay.application.ports.commerce_port import (
    CartRepository,
    EvidenceRepository,
    InventoryRepository,
    MerchantRepository,
    ProductRepository,
    VariantRepository,
)
from agentpay.application.ports.daily_spend_port import DailySpendLedger
from agentpay.application.ports.identity_port import (
    AgentPermissionsRepository,
    AgentRepository,
    TenantRepository,
)
from agentpay.application.ports.payment_port import (
    IdempotencyStore,
    OrderRepository,
    PaymentProvider,
    PaymentRepository,
    ProviderTransactionMappingRepository,
)
from agentpay.application.services.approval_service import ApprovalService
from agentpay.application.services.daily_spend_service import LocalDailySpendLedger
from agentpay.application.services.execution_ownership import ExecutionClaim
from agentpay.application.services.identity_service import AgentAuthorizationService
from agentpay.domain.action_request import ActionRequest, ActionStatus, Intent, ResourceRef
from agentpay.domain.approval import Approval, ApprovalAlreadyConsumedError, ApprovalStatus
from agentpay.domain.audit import AuditEventType
from agentpay.domain.cart import Cart, CartItem, CartStatus
from agentpay.domain.commerce import Inventory, MerchantStatus, Product, ProductVariant
from agentpay.domain.decision import (
    Decision,
    DecisionContext,
    DecisionFactor,
    DecisionRecommendation,
    RiskLevel,
)
from agentpay.domain.errors import (
    ApprovalBindingMismatchError,
    ApprovalExpiredError,
    CrossTenantAccessError,
    CurrencyMismatchError,
    DomainError,
    IdempotencyConflictError,
    IdempotencyInProgressError,
    InsufficientInventoryError,
    InvalidCommerceError,
    InvalidIdentityError,
    ToolExecutionUnavailableError,
)
from agentpay.domain.evidence import (
    Evidence,
    EvidenceConflict,
    EvidenceConflictDetector,
    EvidenceSource,
    EvidenceSourceType,
    EvidenceType,
)
from agentpay.domain.execution_ownership import ExecutionPhase, is_execution_replay
from agentpay.domain.money import Money, total_money
from agentpay.domain.payments import (
    IdempotencyRecord,
    Order,
    OrderStatus,
    PaymentAttempt,
    PaymentStatus,
    ProviderTransactionMapping,
)
from agentpay.domain.policy import (
    PolicyDecision,
    PolicyEvaluationResult,
    SpendingLimits,
    SpendingPolicyEngine,
    SpendingPolicyRequest,
    combine_with_advisory,
)
from agentpay.domain.safety import AgentLoopTracker
from agentpay.domain.tool_registry import (
    ToolDefinition,
    ToolRegistry,
    build_default_tool_registry,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class PurchaseExecutionResult:
    """The outcome of a canonical purchase orchestration request (§6, §74)."""

    action_id: str
    tenant_id: str
    status: ActionStatus
    decision: PolicyDecision
    order: Order | None = None
    payment: PaymentAttempt | None = None
    approval: Approval | None = None
    decision_summary: Decision | None = None
    conflicts: tuple[EvidenceConflict, ...] = field(default_factory=tuple)
    rejection_reason: str | None = None


@dataclass(frozen=True, slots=True)
class CartCheckoutResult:
    """The outcome of a canonical multi-item cart checkout request (ADR-0006)."""

    action_id: str
    tenant_id: str
    status: ActionStatus
    decision: PolicyDecision
    cart: Cart | None = None
    orders: tuple[Order, ...] = field(default_factory=tuple)
    payment: PaymentAttempt | None = None
    approval: Approval | None = None
    decision_summary: Decision | None = None
    conflicts: tuple[EvidenceConflict, ...] = field(default_factory=tuple)
    rejection_reason: str | None = None


class PurchaseOrchestrator:
    """The canonical domain use-case orchestrator for AgentPay commerce transactions."""

    def __init__(
        self,
        tenant_repo: TenantRepository | None = None,
        agent_repo: AgentRepository | None = None,
        permissions_repo: AgentPermissionsRepository | None = None,
        auth_service: AgentAuthorizationService | None = None,
        merchant_repo: MerchantRepository | None = None,
        product_repo: ProductRepository | None = None,
        variant_repo: VariantRepository | None = None,
        inventory_repo: InventoryRepository | None = None,
        evidence_repo: EvidenceRepository | None = None,
        cart_repo: CartRepository | None = None,
        decision_engine: DecisionEngine | None = None,
        policy_engine: SpendingPolicyEngine | None = None,
        approval_service: ApprovalService | None = None,
        approval_repo: ApprovalRepository | None = None,
        payment_provider: PaymentProvider | None = None,
        payment_repo: PaymentRepository | None = None,
        order_repo: OrderRepository | None = None,
        idempotency_store: IdempotencyStore | None = None,
        audit_ledger: AuditLedger | None = None,
        tool_registry: ToolRegistry | None = None,
        provider_mapping_repo: ProviderTransactionMappingRepository | None = None,
        daily_spend_ledger: DailySpendLedger | None = None,
    ) -> None:
        self._tenant_repo = tenant_repo
        self._agent_repo = agent_repo
        self._permissions_repo = permissions_repo
        self._tool_registry = (
            tool_registry if tool_registry is not None else build_default_tool_registry()
        )
        self._auth_service = auth_service or AgentAuthorizationService(
            tenant_repo=tenant_repo,
            agent_repo=agent_repo,
            permissions_repo=permissions_repo,
            tool_registry=self._tool_registry,
        )
        self._merchant_repo = merchant_repo
        self._product_repo = product_repo
        self._variant_repo = variant_repo
        self._inventory_repo = inventory_repo
        self._evidence_repo = evidence_repo
        self._cart_repo = cart_repo
        self._decision_engine = decision_engine
        self._policy_engine = policy_engine or SpendingPolicyEngine()
        self._approval_repo = approval_repo
        self._approval_service = approval_service or ApprovalService(approval_repo=approval_repo)
        self._payment_provider = payment_provider
        self._payment_repo = payment_repo
        self._order_repo = order_repo
        self._idempotency_store = idempotency_store
        self._audit_ledger = audit_ledger
        self._provider_mapping_repo: ProviderTransactionMappingRepository | None = (
            provider_mapping_repo
        )
        self._approval_lock = threading.Lock()
        self._loop_trackers: dict[str, AgentLoopTracker] = {}
        self._daily_spend_ledger = daily_spend_ledger or LocalDailySpendLedger()
        # Striped per-(tenant, cart) checkout locks: two concurrent checkouts of the
        # same ACTIVE cart must never both reach the payment pipeline (§43, §177).
        # Process-local by design; a multi-process deployment would additionally
        # require a database-level atomic claim on the cart.
        self._cart_checkout_locks: tuple[threading.RLock, ...] = tuple(
            threading.RLock() for _ in range(64)
        )

    def _cart_checkout_lock(self, tenant_id: str, cart_id: str) -> threading.RLock:
        """Return the striped lock serializing checkout for this cart (ADR-0006)."""
        key = f"{tenant_id}:{cart_id}"
        return self._cart_checkout_locks[hash(key) % len(self._cart_checkout_locks)]

    @contextlib.contextmanager
    def _execution_scope(
        self,
        action: ActionRequest,
        tenant_id: str,
        key: str,
        operation_type: str,
        fingerprint: str,
        *,
        cart_id: str | None = None,
        approval_id: str | None = None,
    ) -> Iterator[ExecutionClaim]:
        if action.tenant_id != tenant_id:
            raise CrossTenantAccessError("ActionRequest tenant does not match context")
        claim = ExecutionClaim(
            self._idempotency_store,
            tenant_id,
            key,
            operation_type,
            fingerprint,
            f"exec_{uuid.uuid4().hex}",
        )
        if self._idempotency_store is not None and not self._idempotency_store.acquire_execution(
            tenant_id,
            key,
            operation_type,
            fingerprint,
            claim.owner_token,
            cart_id=cart_id,
            approval_id=approval_id,
        ):
            raise IdempotencyInProgressError(
                "An identical execution is in progress or awaiting reconciliation"
            )
        if claim.store is not None:
            record = claim.store.get_execution(tenant_id, key)
            if record is None:
                raise IdempotencyInProgressError("Execution ownership changed during acquisition")
            if record.owner_token != claim.owner_token:
                cached = claim.store.get(tenant_id, key)
                if not is_execution_replay(record, cached, operation_type, approval_id):
                    raise IdempotencyInProgressError(
                        "Execution ownership changed during acquisition"
                    )
                claim.replay_only = True
            elif record.phase is not ExecutionPhase.CLAIMED:
                raise IdempotencyInProgressError("Execution ownership changed during acquisition")
            claim.claimed_at = record.updated_at
        try:
            yield claim
        except BaseException:
            if claim.compensated and claim.saved_result is not None:
                try:
                    claim.save_result(claim.saved_result, complete=True)
                    claim.finish()
                except Exception:
                    logger.exception("Compensated execution result finalization failed")
            self._abandon_execution(claim, cart_id)
            raise

    def _abandon_execution(self, claim: ExecutionClaim, cart_id: str | None) -> None:
        if claim.replay_only or claim.phase is not ExecutionPhase.CLAIMED or claim.store is None:
            return
        if not claim.store.cancel_execution(claim.tenant_id, claim.key, claim.owner_token):
            return
        if cart_id is not None and self._cart_repo is not None:
            self._cart_repo.mark_active(
                claim.tenant_id, cart_id, expected_claim_id=claim.owner_token
            )
            cart = self._cart_repo.get(claim.tenant_id, cart_id)
            if (
                cart is not None
                and cart.status is CartStatus.PROCESSING
                and cart.checkout_claim_id == claim.owner_token
            ):
                return
            claim.store.finish_execution(claim.tenant_id, claim.key, claim.owner_token)

    def _complete_execution(
        self,
        claim: ExecutionClaim,
        result: PurchaseExecutionResult | CartCheckoutResult,
        action: ActionRequest,
        approval_id: str | None = None,
    ) -> None:
        if claim.replay_only:
            return
        if claim.saved_result is not None:
            claim.save_result(claim.saved_result, complete=True)
            claim.finish()
            return
        if claim.phase is ExecutionPhase.CLAIMED and not claim.result_persisted:
            self._abandon_execution(
                claim, action.resource.id if isinstance(result, CartCheckoutResult) else None
            )
            return
        if claim.phase is not ExecutionPhase.CLAIMED and not claim.result_persisted:
            # Known normal outcomes after effects must also be replayable. Exceptions
            # never reach here and retain their durable execution fence.
            data: dict[str, Any] = {
                "action_id": action.action_id,
                "status": result.status.value,
                "decision": result.decision.value,
                "request_fingerprint": claim.request_fingerprint,
                "approval_id": approval_id,
                "rejection_reason": result.rejection_reason,
            }
            if action.amount is not None:
                data.update(amount_minor=action.amount.minor_units, currency=action.amount.currency)
            if result.payment is not None:
                data["payment_id"] = result.payment.attempt_id
            if isinstance(result, CartCheckoutResult):
                data["cart_id"] = action.resource.id
                data["order_ids"] = [o.order_id for o in result.orders]
            elif result.order is not None:
                data["order_id"] = result.order.order_id
            claim.save_result(
                IdempotencyRecord(
                    key=claim.key,
                    tenant_id=claim.tenant_id,
                    operation_type=claim.operation_type,
                    request_hash=action.action_id,
                    result_data=data,
                ),
                complete=True,
            )
        claim.finish()

    def _save_execution_result(
        self,
        tenant_id: str,
        claim: ExecutionClaim | None,
        record: IdempotencyRecord,
    ) -> None:
        if claim is not None:
            claim.save_result(record)
        elif self._idempotency_store is not None:
            self._idempotency_store.save(tenant_id, record)

    def _compensate_captured_execution(
        self,
        claim: ExecutionClaim,
        action: ActionRequest,
        payment: PaymentAttempt,
        orders: list[Order],
        reason: str,
        trace_id: str | None,
        cart: Cart | None = None,
        approval: Approval | None = None,
    ) -> None:
        """Compensate a correlated capture once; ambiguous failures retain the fence.

        The execution cannot be reacquired after dispatch. A refund interruption
        therefore never causes another refund submission. Inventory uses the same
        operation identity as refund settlement, including when order rollback fails.
        Only fully compensated outcomes become replayable at the outer boundary.
        """
        if (
            claim.replay_only
            or claim.phase is not ExecutionPhase.DISPATCH_STARTED
            or payment.status is not PaymentStatus.CAPTURED
            or payment.tenant_id != action.tenant_id
            or payment.intent_id != f"intent_{action.action_id}"
            or payment.amount != action.amount
            or payment.idempotency_key != claim.key
            or self._payment_provider is None
        ):
            return
        try:
            if claim.store is not None:
                execution = claim.store.get_execution(claim.tenant_id, claim.key)
                if (
                    execution is None
                    or execution.owner_token != claim.owner_token
                    or execution.phase is not ExecutionPhase.DISPATCH_STARTED
                    or execution.payment_attempt_id != payment.attempt_id
                    or execution.cart_id != (cart.cart_id if cart is not None else None)
                ):
                    return
            if cart is not None and self._cart_repo is not None:
                current = self._cart_repo.get(claim.tenant_id, cart.cart_id)
                if (
                    current is None
                    or current.status is not CartStatus.PROCESSING
                    or current.checkout_claim_id != claim.owner_token
                ):
                    return
            refund = self._payment_provider.refund(
                tenant_id=claim.tenant_id,
                attempt_id=payment.attempt_id,
                amount=payment.amount,
                reason=reason,
            )
            if (
                refund.tenant_id != claim.tenant_id
                or refund.payment_attempt_id != payment.attempt_id
                or refund.amount != payment.amount
            ):
                raise InvalidCommerceError("Compensation refund does not match captured payment")
            refunded = payment.transition_to(PaymentStatus.REFUNDED)
            if self._payment_repo is not None:
                self._payment_repo.save(claim.tenant_id, refunded)
            compensated = True
            for order in orders:
                try:
                    if self._inventory_repo is not None:
                        self._inventory_repo.release_once(
                            claim.tenant_id,
                            order.variant_id,
                            order.quantity,
                            operation_id=f"refund:{payment.attempt_id}:{order.order_id}",
                        )
                    if self._order_repo is not None:
                        stored = self._order_repo.get(claim.tenant_id, order.order_id)
                        if stored is not None:
                            cancellation_reason = (
                                "Saga compensation: cart checkout persistence failure"
                                if cart is not None
                                else reason
                            )
                            self._order_repo.save(
                                claim.tenant_id, stored.cancel(reason=cancellation_reason)
                            )
                except Exception:
                    compensated = False
                    logger.exception(
                        "Captured execution order compensation failed",
                        extra={"tenant_id": claim.tenant_id, "order_id": order.order_id},
                    )
            self._release_daily_spend(
                claim.tenant_id,
                action.agent_id,
                payment.amount.minor_units,
                allocation_id=action.action_id,
            )
            if compensated and cart is not None and self._cart_repo is not None:
                compensated = self._cart_repo.mark_active(
                    claim.tenant_id, cart.cart_id, expected_claim_id=claim.owner_token
                )
            self._audit(
                AuditEventType.ORDER_CANCELLED,
                action,
                claim.tenant_id,
                actor="order_service",
                data={
                    "reason": reason,
                    "payment_id": payment.attempt_id,
                    "refund_id": refund.refund_id,
                },
                trace_id=trace_id,
            )
            if compensated:
                data: dict[str, Any] = {
                    "action_id": action.action_id,
                    "status": ActionStatus.FAILED.value,
                    "decision": PolicyDecision.ALLOW.value,
                    "request_fingerprint": claim.request_fingerprint,
                    "approval_id": approval.approval_id if approval is not None else None,
                    "payment_id": payment.attempt_id,
                    "refund_id": refund.refund_id,
                    "amount_minor": payment.amount.minor_units,
                    "currency": payment.amount.currency,
                    "rejection_reason": reason,
                }
                if cart is not None:
                    data["cart_id"] = cart.cart_id
                claim.save_result(
                    IdempotencyRecord(
                        key=claim.key,
                        tenant_id=claim.tenant_id,
                        operation_type=claim.operation_type,
                        request_hash=action.action_id,
                        result_data=data,
                    )
                )
                claim.compensated = True
        except Exception:
            # Preserve the original persistence exception and durable ownership.
            logger.exception(
                "Captured execution compensation failed",
                extra={"tenant_id": claim.tenant_id, "attempt_id": payment.attempt_id},
            )

    def _claimed_execution_cart(
        self,
        tenant_id: str,
        cart_id: str,
        claim_id: str,
        claim: ExecutionClaim | None,
    ) -> Cart:
        if self._cart_repo is None:
            raise InvalidCommerceError("Cart repository not configured")
        cart = self._cart_repo.get(tenant_id, cart_id)
        if (
            claim is not None
            and claim.store is not None
            and not claim.store.bind_execution_cart(
                tenant_id, claim.key, claim.owner_token, cart_id
            )
        ):
            self._cart_repo.mark_active(tenant_id, cart_id, expected_claim_id=claim_id)
            raise IdempotencyInProgressError("Execution ownership changed during cart acquisition")
        if (
            cart is None
            or cart.checkout_claim_id != claim_id
            or cart.status is not CartStatus.PROCESSING
        ):
            raise IdempotencyInProgressError("Cart checkout ownership changed")
        return cart

    def _prevalidate_uncached_action(
        self,
        action: ActionRequest,
        tenant_id: str,
        key: str,
        trace_id: str | None,
        *,
        cart_id: str | None = None,
    ) -> str | None:
        """Reject unauthorized fresh requests without binding an execution key.

        Cached results retain their canonical request-binding and read-only replay
        path. Successful prevalidation does not replace authorization inside the
        owned execution, where changes to identity or permissions are rechecked.
        """
        if action.tenant_id != tenant_id:
            raise CrossTenantAccessError("ActionRequest tenant does not match context")
        if (
            self._idempotency_store is not None
            and self._idempotency_store.get(tenant_id, key) is not None
        ):
            return None
        agent = (
            self._agent_repo.get(tenant_id, action.agent_id)
            if self._agent_repo is not None
            else None
        )
        denial_data: dict[str, object]
        if agent is None:
            reason = f"Agent '{action.agent_id}' not found in tenant '{tenant_id}'"
            denial_data = {
                "decision": "DENIED",
                "reason": "UNREGISTERED_AGENT",
                "agent_id": action.agent_id,
            }
        else:
            try:
                self._auth_service.authorize_action(agent, action, tenant_id)
            except DomainError as err:
                reason = f"Authorization rejected: {err}"
                denial_data = {"decision": "DENIED", "error": str(err)}
            else:
                return None
        request_data: dict[str, object] = {
            "action": action.action,
            "amount": str(action.amount),
        }
        if cart_id is not None:
            request_data["cart_id"] = cart_id
        self._audit(
            AuditEventType.ACTION_REQUESTED,
            action,
            tenant_id,
            actor=action.agent_id,
            data=request_data,
            trace_id=trace_id,
        )
        self._audit(
            AuditEventType.POLICY_EVALUATED,
            action,
            tenant_id,
            actor="auth_service",
            data=denial_data,
            trace_id=trace_id,
        )
        return reason

    def _prevalidate_uncached_approval(
        self,
        approval_id: str,
        action: ActionRequest,
        tenant_id: str,
        key: str,
        *,
        variant_id: str | None = None,
    ) -> None:
        """Reject an unbound caller before it can reserve a fresh execution key.

        Existing results keep the canonical cached-request validation path. This
        read-only check neither consumes approval nor grants execution authority.
        """
        if action.tenant_id != tenant_id:
            raise CrossTenantAccessError("ActionRequest tenant does not match context")
        if (
            self._idempotency_store is not None
            and self._idempotency_store.get(tenant_id, key) is not None
        ):
            return
        if self._approval_repo is None:
            raise InvalidCommerceError("Approval repository not configured")
        approval = self._approval_repo.get(tenant_id, approval_id)
        if approval is None:
            raise InvalidCommerceError(
                f"Approval '{approval_id}' not found in tenant '{tenant_id}'"
            )
        if variant_id is not None:
            merchant_id = self._resolve_action_merchant_id(tenant_id, action, variant_id)
        else:
            cart = (
                self._cart_repo.get(tenant_id, action.resource.id)
                if self._cart_repo is not None
                else None
            )
            merchant_id = cart.merchant_id if cart is not None else None
        self._approval_service.verify_binding(approval, action, merchant_id=merchant_id)

    def _get_spent_today_minor(self, tenant_id: str, agent_id: str) -> int:
        """Cumulative minor units this agent has spent in the tenant today (UTC)."""
        return self._daily_spend_ledger.get_spent_today(
            tenant_id, agent_id, datetime.now(UTC).date()
        )

    def _record_daily_spend(self, tenant_id: str, agent_id: str, amount_minor: int) -> None:
        """Add a completed purchase to the agent's daily spend ledger."""
        self._daily_spend_ledger.allocate(
            tenant_id, agent_id, datetime.now(UTC).date(), amount_minor
        )

    def _allocate_daily_spend(
        self,
        tenant_id: str,
        agent_id: str,
        amount_minor: int,
        allocation_id: str | None = None,
    ) -> None:
        """Pre-allocate spend, retaining identity when execution can settle asynchronously."""
        self._daily_spend_ledger.allocate(
            tenant_id, agent_id, datetime.now(UTC).date(), amount_minor, allocation_id
        )

    def _release_daily_spend(
        self,
        tenant_id: str,
        agent_id: str,
        amount_minor: int,
        allocation_id: str | None = None,
    ) -> None:
        """Compensate an execution once, including after midnight or nested exceptions."""
        if allocation_id is not None:
            self._daily_spend_ledger.release_allocation(tenant_id, allocation_id)
        else:
            self._daily_spend_ledger.release(
                tenant_id, agent_id, datetime.now(UTC).date(), amount_minor
            )

    def _check_and_allocate_daily_spend(
        self,
        tenant_id: str,
        agent_id: str,
        amount: Money,
        limits: SpendingLimits,
        advisory: Decision | None = None,
        allocation_id: str | None = None,
        execution_claim: ExecutionClaim | None = None,
    ) -> tuple[PolicyEvaluationResult, PolicyEvaluationResult]:
        """Evaluate policy and pre-allocate against an authoritative shared balance (ADR-0019)."""
        day = datetime.now(UTC).date()
        while True:
            spent_today = self._daily_spend_ledger.get_spent_today(tenant_id, agent_id, day)
            policy_only_result = self._policy_engine.evaluate(
                request=SpendingPolicyRequest(amount=amount, spent_today_minor=spent_today),
                limits=limits,
                policy_version="spending-policy-v1",
            )
            combined_result = combine_with_advisory(policy_only_result, advisory)
            if combined_result.decision is not PolicyDecision.ALLOW:
                return policy_only_result, combined_result
            if execution_claim is not None:
                execution_claim.effects()
            allocation = self._daily_spend_ledger.try_allocate(
                tenant_id,
                agent_id,
                day,
                amount.minor_units,
                spent_today,
                allocation_id,
            )
            if allocation.allocated:
                return policy_only_result, combined_result

    def _audit_policy_or_release(
        self,
        action: ActionRequest,
        tenant_id: str,
        combined_result: PolicyEvaluationResult,
        data: dict[str, object],
        trace_id: str | None,
    ) -> None:
        """Record POLICY_EVALUATED; an audit failure after ALLOW releases the allocation (§3.10).

        The durable ledger (ADR-0019) would otherwise keep the spend counted for the rest of
        the UTC day although no payment was ever attempted.
        """
        try:
            self._audit(
                AuditEventType.POLICY_EVALUATED,
                action,
                tenant_id,
                actor="policy_engine",
                data=data,
                trace_id=trace_id,
            )
        except Exception:
            if combined_result.decision is PolicyDecision.ALLOW and action.amount is not None:
                self._release_daily_spend(
                    tenant_id,
                    action.agent_id,
                    action.amount.minor_units,
                    allocation_id=action.action_id,
                )
            raise

    @staticmethod
    def _settled_replay_status(
        cached_status: ActionStatus, payment: PaymentAttempt | None, orders: list[Order]
    ) -> ActionStatus:
        """A durable pending marker may predate its asynchronously settled payment."""
        if payment is None:
            return cached_status
        if payment.status in (PaymentStatus.FAILED, PaymentStatus.DECLINED):
            return ActionStatus.FAILED
        if (
            payment.is_successful
            and orders
            and all(
                order.status
                in (
                    OrderStatus.CONFIRMED,
                    OrderStatus.FULFILLING,
                    OrderStatus.SHIPPED,
                    OrderStatus.DELIVERED,
                    OrderStatus.REFUNDED,
                )
                for order in orders
            )
        ):
            return ActionStatus.COMPLETED
        return cached_status

    @staticmethod
    def _idempotency_fingerprint(
        action: ActionRequest,
        operation_type: str,
        *,
        variant_id: str | None = None,
        quantity: int | None = None,
        cart_id: str | None = None,
        approval_id: str | None = None,
    ) -> str:
        """Hash execution semantics, excluding transport-created requested_at."""
        amount = action.amount
        budget = action.intent.budget_max
        payload = {
            "version": 1,
            "operation_type": operation_type,
            "action": {
                "action_id": action.action_id,
                "tenant_id": action.tenant_id,
                "principal_id": action.principal_id,
                "agent_id": action.agent_id,
                "domain": action.domain,
                "action": action.action,
                "resource": {"type": action.resource.type, "id": action.resource.id},
                "version": action.version,
                "amount": (
                    {"minor_units": amount.minor_units, "currency": amount.currency}
                    if amount is not None
                    else None
                ),
                "authorization_mode": action.authorization_mode.value,
                "intent": {
                    "purpose": action.intent.purpose,
                    "budget_max": (
                        {"minor_units": budget.minor_units, "currency": budget.currency}
                        if budget is not None
                        else None
                    ),
                },
            },
            "execution": {
                "variant_id": variant_id,
                "quantity": quantity,
                "cart_id": cart_id,
                "approval_id": approval_id,
            },
        }
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    @staticmethod
    def _idempotency_conflict(key: str, reason: str) -> IdempotencyConflictError:
        return IdempotencyConflictError(f"Idempotency key '{key}' conflict: {reason}")

    def _fingerprint_with_cached_amount(
        self,
        existing: IdempotencyRecord,
        action: ActionRequest,
        operation_type: str,
        *,
        variant_id: str | None = None,
        quantity: int | None = None,
        cart_id: str | None = None,
        approval_id: str | None = None,
    ) -> str | None:
        amount_minor = existing.result_data.get("amount_minor")
        currency = existing.result_data.get("currency")
        if (
            isinstance(amount_minor, bool)
            or not isinstance(amount_minor, int)
            or not isinstance(currency, str)
        ):
            return None
        return self._idempotency_fingerprint(
            replace(action, amount=Money(amount_minor, currency)),
            operation_type,
            variant_id=variant_id,
            quantity=quantity,
            cart_id=cart_id,
            approval_id=approval_id,
        )

    def _validate_cached_idempotency_request(
        self,
        existing: IdempotencyRecord,
        action: ActionRequest,
        idempotency_key: str,
        operation_type: str,
        fingerprint: str,
        *,
        approval_id: str | None = None,
        allow_approval_transition: bool = False,
        pending_request_fingerprint: str | None = None,
        fingerprint_with_stored_amount: str | None = None,
        legacy_request_matches: bool,
    ) -> bool:
        """Validate a cache hit. True means resume an approved pending execution."""
        data = existing.result_data
        pending_approval_transition = (
            allow_approval_transition
            and approval_id is not None
            and data.get("status") == ActionStatus.AWAITING_APPROVAL.value
            and data.get("approval_id") == approval_id
        )
        expected_amount_minor = data.get("amount_minor")
        incoming_amount_minor = action.amount.minor_units if action.amount is not None else None
        amount_differs = (
            expected_amount_minor is not None
            and incoming_amount_minor is not None
            and incoming_amount_minor != expected_amount_minor
        )
        if amount_differs and not pending_approval_transition:
            raise self._idempotency_conflict(
                idempotency_key,
                f"stored amount {expected_amount_minor} != incoming amount {incoming_amount_minor}",
            )
        expected_currency = data.get("currency")
        if (
            expected_currency is not None
            and action.amount is not None
            and action.amount.currency != expected_currency
        ):
            raise self._idempotency_conflict(
                idempotency_key,
                f"stored currency '{expected_currency}' != incoming currency "
                f"'{action.amount.currency}'",
            )
        stored_action_id = data.get("action_id", existing.request_hash)
        if stored_action_id and stored_action_id != action.action_id:
            raise self._idempotency_conflict(
                idempotency_key,
                f"stored action '{stored_action_id}' != incoming action '{action.action_id}'",
            )
        if existing.operation_type != operation_type:
            raise self._idempotency_conflict(
                idempotency_key,
                f"stored operation '{existing.operation_type}' != incoming operation "
                f"'{operation_type}'",
            )

        stored_fingerprint = data.get("request_fingerprint")
        if stored_fingerprint is not None:
            if stored_fingerprint != fingerprint:
                if (
                    pending_approval_transition
                    and pending_request_fingerprint == stored_fingerprint
                ):
                    return True
                if (
                    pending_approval_transition
                    and fingerprint_with_stored_amount == stored_fingerprint
                ):
                    # Keep existing approval-binding diagnostics for a changed amount;
                    # the exact pending approval still rejects it before execution.
                    return True
                raise self._idempotency_conflict(idempotency_key, "request fingerprint differs")
        elif not legacy_request_matches:
            raise self._idempotency_conflict(
                idempotency_key, "legacy result does not prove matching request ownership"
            )

        stored_approval_id = data.get("approval_id")
        stored_status = data.get("status")
        if stored_status == ActionStatus.AWAITING_APPROVAL.value:
            if approval_id is None:
                return False
            if allow_approval_transition and stored_approval_id == approval_id:
                return True
            raise self._idempotency_conflict(idempotency_key, "approval identity differs")

        if stored_approval_id != approval_id:
            raise self._idempotency_conflict(idempotency_key, "approval identity differs")
        return False

    def _legacy_single_request_matches(
        self,
        existing: IdempotencyRecord,
        action: ActionRequest,
        variant_id: str,
        quantity: int,
        approval_id: str | None,
    ) -> bool:
        """Establish legacy purchase ownership from durable order/catalog records."""
        data = existing.result_data
        if approval_id is not None or data.get("approval_id") is not None:
            return False
        if action.amount is None or data.get("amount_minor") != action.amount.minor_units:
            return False
        if data.get("currency") != action.amount.currency:
            return False
        order_id = data.get("order_id")
        if not isinstance(order_id, str) or self._order_repo is None:
            return False
        order = self._order_repo.get(action.tenant_id, order_id)
        if (
            order is None
            or order.buyer_id != action.principal_id
            or order.agent_id != action.agent_id
            or order.variant_id != variant_id
            or order.quantity != quantity
            or order.total_amount != action.amount
        ):
            return False
        if self._variant_repo is None or self._product_repo is None:
            return False
        variant = self._variant_repo.get(action.tenant_id, order.variant_id)
        product = (
            self._product_repo.get(action.tenant_id, variant.product_id)
            if variant is not None
            else None
        )
        return product is not None and product.product_id == action.resource.id

    def _legacy_cart_request_matches(
        self,
        existing: IdempotencyRecord,
        action: ActionRequest,
        cart_id: str,
        approval_id: str | None,
    ) -> bool:
        """Establish legacy cart ownership from the persisted cart and any order lines."""
        data = existing.result_data
        if approval_id is not None or data.get("approval_id") is not None:
            return False
        if action.amount is None or data.get("amount_minor") != action.amount.minor_units:
            return False
        if data.get("currency") != action.amount.currency:
            return False
        stored_cart_id = data.get("cart_id")
        if stored_cart_id != cart_id or action.resource.id != cart_id or self._cart_repo is None:
            return False
        cart = self._cart_repo.get(action.tenant_id, cart_id)
        if (
            cart is None
            or cart.principal_id != action.principal_id
            or cart.agent_id != action.agent_id
        ):
            return False
        raw_order_ids = data.get("order_ids")
        if not isinstance(raw_order_ids, list) or not raw_order_ids:
            return True
        if self._order_repo is None:
            return False
        orders = [
            self._order_repo.get(action.tenant_id, str(order_id)) for order_id in raw_order_ids
        ]
        if any(order is None for order in orders):
            return False
        persisted_lines = {
            (order.variant_id, order.quantity) for order in orders if order is not None
        }
        cart_lines = {(item.variant_id, item.quantity) for item in cart.items}
        return persisted_lines == cart_lines and all(
            order is not None
            and order.buyer_id == action.principal_id
            and order.agent_id == action.agent_id
            for order in orders
        )

    def _resolve_action_merchant_id(
        self, tenant_id: str, action: ActionRequest, variant_id: str | None
    ) -> str | None:
        """Resolve the true merchant for an action via variant→product→merchant (§20, §30).

        Mirrors the resolution applied when an approval is created so binding
        verification compares the same merchant identity on both sides.
        """
        product = None
        if variant_id and self._variant_repo is not None and self._product_repo is not None:
            variant = self._variant_repo.get(tenant_id, variant_id)
            if variant is not None:
                product = self._product_repo.get(tenant_id, variant.product_id)
        if product is None and self._product_repo is not None and action.resource.id:
            product = self._product_repo.get(tenant_id, action.resource.id)
        if product is not None and product.merchant_id:
            return product.merchant_id
        return None

    def execute_tool(
        self,
        tenant_id: str,
        agent_id: str,
        tool_name: str,
        parameters: dict[str, Any] | None = None,
        trace_id: str | None = None,
    ) -> dict[str, Any]:
        """Execute a registered and authorized tool on behalf of an agent (§26, §27)."""
        params = parameters or {}

        # 1. Retrieve agent within tenant partition (§49, §50)
        agent = None
        if self._agent_repo is not None:
            agent = self._agent_repo.get(tenant_id, agent_id)

        if agent is None:
            raise InvalidIdentityError(f"Agent '{agent_id}' not found in tenant '{tenant_id}'")

        # 2. Authorize tool via authorization service & tool registry (§26, §27)
        tool_def: ToolDefinition = self._auth_service.authorize_tool_call(agent, tool_name)

        # 3. Track loop budget (§64)
        tracker_key = f"{tenant_id}:{agent_id}"
        tracker = self._loop_trackers.setdefault(tracker_key, AgentLoopTracker())
        tracker.record_tool_call()

        # 4. Audit tool execution attempt (§45)
        if self._audit_ledger is not None:
            self._audit_ledger.record_event(
                event_type=AuditEventType.ACTION_REQUESTED,
                action_id=f"tool_exec_{uuid.uuid4().hex[:12]}",
                tenant_id=tenant_id,
                actor=agent_id,
                data={
                    "tool_name": tool_name,
                    "risk_tier": tool_def.risk_tier.value,
                    "parameters": params,
                },
                agent_id=agent_id,
                trace_id=trace_id,
            )

        # 5. Dispatch based on tool name
        result_data: dict[str, Any] = {}
        if tool_name == "search_products":
            query = str(params.get("query", ""))
            products = []
            if self._product_repo is not None:
                products = [
                    {
                        "product_id": p.product_id,
                        "name": p.name,
                        "category": p.category,
                        "merchant_id": p.merchant_id,
                    }
                    for p in self._product_repo.search(tenant_id, query)
                ]
            result_data = {"products": products}
        elif tool_name == "get_product":
            product_id = str(params.get("product_id", ""))
            p = self._product_repo.get(tenant_id, product_id) if self._product_repo else None
            result_data = {
                "product": {
                    "product_id": p.product_id,
                    "name": p.name,
                    "category": p.category,
                    "description": p.description,
                }
                if p
                else None
            }
        elif tool_name == "check_inventory":
            variant_id = str(params.get("variant_id", ""))
            inv = self._inventory_repo.get(tenant_id, variant_id) if self._inventory_repo else None
            result_data = {
                "variant_id": variant_id,
                "available": inv.available if inv else 0,
                "reserved": inv.reserved if inv else 0,
            }
        elif tool_name == "check_payment_status":
            attempt_id = str(params.get("payment_attempt_id", ""))
            pay = self._payment_repo.get(tenant_id, attempt_id) if self._payment_repo else None
            result_data = {
                "payment_attempt_id": attempt_id,
                "status": pay.status.value if pay else "UNKNOWN",
            }
        elif tool_name == "get_evidence":
            resource_id = str(
                params.get("product_id")
                or params.get("resource_id")
                or params.get("variant_id")
                or ""
            )
            result_data = self.list_catalog_evidence(tenant_id, resource_id)
        elif tool_name == "compare_products":
            raw_ids = params.get("product_ids")
            if not isinstance(raw_ids, list) or len(raw_ids) < 2:
                raise InvalidCommerceError(
                    "compare_products requires a list of at least 2 product_ids"
                )
            comparisons: list[dict[str, Any]] = []
            for raw_id in raw_ids:
                product_id = str(raw_id)
                p = (
                    self._product_repo.get(tenant_id, product_id)
                    if self._product_repo is not None
                    else None
                )
                if p is None:
                    comparisons.append({"product_id": product_id, "found": False})
                    continue
                variant_rows: list[dict[str, Any]] = []
                if self._variant_repo is not None:
                    for variant in self._variant_repo.list_by_product(tenant_id, p.product_id):
                        inv = (
                            self._inventory_repo.get(tenant_id, variant.variant_id)
                            if self._inventory_repo is not None
                            else None
                        )
                        variant_rows.append(
                            {
                                "variant_id": variant.variant_id,
                                "sku": variant.sku,
                                "price_minor": variant.price.minor_units,
                                "currency": variant.price.currency,
                                "available": inv.effective_available if inv else 0,
                            }
                        )
                variant_rows.sort(key=lambda row: (row["price_minor"], row["variant_id"]))
                lowest = variant_rows[0] if variant_rows else None
                comparisons.append(
                    {
                        "product_id": p.product_id,
                        "found": True,
                        "name": p.name,
                        "category": p.category,
                        "merchant_id": p.merchant_id,
                        "lowest_price_minor": lowest["price_minor"] if lowest else None,
                        "currency": lowest["currency"] if lowest else None,
                        "variants": variant_rows,
                    }
                )
            comparisons.sort(
                key=lambda c: (
                    0 if c.get("lowest_price_minor") is not None else (1 if c["found"] else 2),
                    c.get("lowest_price_minor") or 0,
                    c["product_id"],
                )
            )
            result_data = {"products": comparisons}
        elif tool_name == "calculate_total":
            variant_id = str(params.get("variant_id", ""))
            qty_raw = params.get("quantity", 1)
            if isinstance(qty_raw, bool) or not isinstance(qty_raw, int) or qty_raw <= 0:
                raise InvalidCommerceError("calculate_total requires a positive integer quantity")
            v = (
                self._variant_repo.get(tenant_id, variant_id)
                if (self._variant_repo is not None and variant_id)
                else None
            )
            if v is None:
                raise InvalidCommerceError(
                    f"Variant '{variant_id}' not found in tenant '{tenant_id}'"
                )
            total = v.price.multiply(qty_raw)
            result_data = {
                "variant_id": v.variant_id,
                "quantity": qty_raw,
                "unit_price_minor": v.price.minor_units,
                "total_minor": total.minor_units,
                "currency": total.currency,
                "total_display": total.format_amount(),
            }
        elif tool_name == "system_health":
            result_data = {"status": "healthy", "service": "AgentPay Control Plane"}
        else:
            # Registered-but-unimplemented tools (mutating financial or
            # administrative flows belong to the canonical action endpoints)
            # must fail closed rather than report fake success (§2.4, §26, §135).
            raise ToolExecutionUnavailableError(
                f"Tool '{tool_def.name}' is registered but has no executable implementation "
                "on this surface; use the canonical action endpoints "
                "(POST /api/v1/actions or POST /api/v1/approvals/{id}/execute) instead"
            )

        return {
            "tool_name": tool_def.name,
            "risk_tier": tool_def.risk_tier.value,
            "required_capability": tool_def.required_capability,
            "status": "success",
            "result": result_data,
        }

    @staticmethod
    def _serialize_evidence(evidence: Evidence) -> dict[str, Any]:
        return {
            "evidence_id": evidence.evidence_id,
            "resource_id": evidence.resource_id,
            "field_name": evidence.field_name,
            "value": evidence.value,
            "evidence_type": evidence.evidence_type.value,
            "source": {
                "type": evidence.source.type.value,
                "id": evidence.source.id,
                "name": evidence.source.name,
            },
            "observed_at": evidence.observed_at.isoformat(),
        }

    def list_catalog_evidence(self, tenant_id: str, resource_id: str) -> dict[str, Any]:
        """Gather stored evidence snapshots for a product or variant (§32, §38).

        Resolves the requested id as a product first, then as a variant, and
        collects every recorded evidence record for the resource and its
        variants in deterministic order. Unknown ids return an empty payload.
        """
        product = None
        variant = None
        if resource_id and self._product_repo is not None:
            product = self._product_repo.get(tenant_id, resource_id)
        if product is None and resource_id and self._variant_repo is not None:
            variant = self._variant_repo.get(tenant_id, resource_id)
            if variant is not None and self._product_repo is not None:
                product = self._product_repo.get(tenant_id, variant.product_id)

        resource_ids: list[str] = []
        if variant is not None:
            resource_ids.append(variant.variant_id)
        if product is not None:
            resource_ids.append(product.product_id)
            if variant is None and self._variant_repo is not None:
                resource_ids.extend(
                    v.variant_id
                    for v in self._variant_repo.list_by_product(tenant_id, product.product_id)
                )

        evidence_items: list[Evidence] = []
        if self._evidence_repo is not None:
            for rid in resource_ids:
                evidence_items.extend(self._evidence_repo.list_for_resource(tenant_id, rid))
        evidence_items.sort(key=lambda e: (e.observed_at, e.evidence_id))

        return {
            "resource_id": resource_id,
            "product_id": product.product_id if product is not None else None,
            "variant_id": variant.variant_id if variant is not None else None,
            "evidence": [self._serialize_evidence(e) for e in evidence_items],
        }

    def _record_catalog_evidence(
        self,
        tenant_id: str,
        variant: ProductVariant,
        product: Product | None,
        inventory: Inventory | None,
        merchant_id: str | None,
    ) -> None:
        """Persist immutable catalog evidence snapshots observed during verification (§32)."""
        if self._evidence_repo is None:
            return
        observed_at = datetime.now(UTC)
        variant_source = EvidenceSource(
            type=EvidenceSourceType.MERCHANT_CATALOG, id=variant.variant_id
        )
        records: list[Evidence] = [
            Evidence(
                evidence_id=f"evd_{uuid.uuid4().hex[:16]}",
                tenant_id=tenant_id,
                resource_id=variant.variant_id,
                field_name="price",
                value=variant.price.format_amount(),
                evidence_type=EvidenceType.PRICE,
                source=variant_source,
                observed_at=observed_at,
            )
        ]
        if inventory is not None:
            records.append(
                Evidence(
                    evidence_id=f"evd_{uuid.uuid4().hex[:16]}",
                    tenant_id=tenant_id,
                    resource_id=variant.variant_id,
                    field_name="available",
                    value=str(inventory.effective_available),
                    evidence_type=EvidenceType.INVENTORY,
                    source=variant_source,
                    observed_at=observed_at,
                )
            )
        if product is not None:
            product_source = EvidenceSource(
                type=EvidenceSourceType.MERCHANT_CATALOG, id=product.product_id
            )
            records.append(
                Evidence(
                    evidence_id=f"evd_{uuid.uuid4().hex[:16]}",
                    tenant_id=tenant_id,
                    resource_id=product.product_id,
                    field_name="category",
                    value=product.category,
                    evidence_type=EvidenceType.SPECIFICATION,
                    source=product_source,
                    observed_at=observed_at,
                )
            )
            records.append(
                Evidence(
                    evidence_id=f"evd_{uuid.uuid4().hex[:16]}",
                    tenant_id=tenant_id,
                    resource_id=product.product_id,
                    field_name="name",
                    value=product.name,
                    evidence_type=EvidenceType.SPECIFICATION,
                    source=product_source,
                    observed_at=observed_at,
                )
            )
        if merchant_id:
            records.append(
                Evidence(
                    evidence_id=f"evd_{uuid.uuid4().hex[:16]}",
                    tenant_id=tenant_id,
                    resource_id=product.product_id if product is not None else variant.variant_id,
                    field_name="merchant_id",
                    value=merchant_id,
                    evidence_type=EvidenceType.MERCHANT,
                    source=EvidenceSource(
                        type=EvidenceSourceType.MERCHANT_CATALOG,
                        id=product.product_id if product is not None else variant.variant_id,
                    ),
                    observed_at=observed_at,
                )
            )
        for record in records:
            self._evidence_repo.save(tenant_id, record)

    def _audit(
        self,
        event_type: AuditEventType,
        action: ActionRequest,
        tenant_id: str,
        actor: str,
        data: dict[str, object],
        trace_id: str | None = None,
    ) -> None:
        if self._audit_ledger is not None:
            self._audit_ledger.record_event(
                event_type=event_type,
                action_id=action.action_id,
                tenant_id=tenant_id,
                actor=actor,
                data=data,
                agent_id=action.agent_id,
                trace_id=trace_id,
            )

    def execute_purchase(
        self,
        action: ActionRequest,
        tenant_id: str,
        variant_id: str,
        quantity: int = 1,
        idempotency_key: str | None = None,
        trace_id: str | None = None,
    ) -> PurchaseExecutionResult:
        key = idempotency_key or f"idem_{action.action_id}"
        rejection = self._prevalidate_uncached_action(action, tenant_id, key, trace_id)
        if rejection is not None:
            return PurchaseExecutionResult(
                action_id=action.action_id,
                tenant_id=tenant_id,
                status=ActionStatus.FAILED,
                decision=PolicyDecision.DENY,
                rejection_reason=rejection,
            )
        with self._execution_scope(
            action,
            tenant_id,
            key,
            "purchase",
            self._idempotency_fingerprint(
                action, "purchase", variant_id=variant_id, quantity=quantity
            ),
        ) as claim:
            result = self._execute_purchase(
                action, tenant_id, variant_id, quantity, key, trace_id, execution_claim=claim
            )
            self._complete_execution(claim, result, action)
            return result

    def _execute_purchase(
        self,
        action: ActionRequest,
        tenant_id: str,
        variant_id: str,
        quantity: int = 1,
        idempotency_key: str | None = None,
        trace_id: str | None = None,
        *,
        execution_claim: ExecutionClaim | None = None,
    ) -> PurchaseExecutionResult:
        """Execute the canonical end-to-end purchase flow (§74)."""
        # 1. Multi-tenant context validation (§49, §50)
        if action.tenant_id != tenant_id:
            raise CrossTenantAccessError("ActionRequest tenant does not match context")

        # Every action has a stable fallback key so a transport retry is replayed
        # even when the caller omitted the optional HTTP idempotency header.
        idempotency_key = idempotency_key or f"idem_{action.action_id}"

        # 1b. Idempotency Check (§42, §177 Vector 2)
        if self._idempotency_store is not None:
            existing = self._idempotency_store.get(tenant_id, idempotency_key)
            if existing is not None:
                fingerprint = self._idempotency_fingerprint(
                    action, "purchase", variant_id=variant_id, quantity=quantity
                )
                self._validate_cached_idempotency_request(
                    existing,
                    action,
                    idempotency_key,
                    "purchase",
                    fingerprint,
                    legacy_request_matches=self._legacy_single_request_matches(
                        existing, action, variant_id, quantity, None
                    ),
                )

                cached_order = None
                order_id = existing.result_data.get("order_id")
                if order_id and self._order_repo is not None:
                    cached_order = self._order_repo.get(tenant_id, order_id)
                cached_payment = None
                payment_id = existing.result_data.get("payment_id")
                if payment_id and self._payment_repo is not None:
                    cached_payment = self._payment_repo.get(tenant_id, payment_id)
                status_raw = existing.result_data.get("status", "COMPLETED")
                try:
                    cached_status = ActionStatus(status_raw)
                except ValueError:
                    cached_status = ActionStatus.COMPLETED
                decision_raw = existing.result_data.get("decision", "ALLOW")
                try:
                    cached_decision = PolicyDecision(decision_raw)
                except ValueError:
                    cached_decision = PolicyDecision.ALLOW
                cached_approval = None
                approval_id = existing.result_data.get("approval_id")
                if approval_id is not None and self._approval_repo is not None:
                    cached_approval = self._approval_repo.get(tenant_id, str(approval_id))
                if cached_status is ActionStatus.AWAITING_APPROVAL and cached_approval is None:
                    raise self._idempotency_conflict(
                        idempotency_key, "pending approval record is missing"
                    )
                return PurchaseExecutionResult(
                    action_id=action.action_id,
                    tenant_id=tenant_id,
                    status=self._settled_replay_status(
                        cached_status, cached_payment, [cached_order] if cached_order else []
                    ),
                    decision=cached_decision,
                    order=cached_order,
                    payment=cached_payment,
                    approval=cached_approval,
                )

        # 2. Audit Intent receipt (§45)
        self._audit(
            AuditEventType.ACTION_REQUESTED,
            action,
            tenant_id,
            actor=action.agent_id,
            data={"action": action.action, "amount": str(action.amount)},
            trace_id=trace_id,
        )

        # 3. Agent Identity & Authorization validation (§15, §16, §177 Vectors 1 & 4)
        agent = None
        if self._agent_repo is not None:
            agent = self._agent_repo.get(tenant_id, action.agent_id)

        if agent is None:
            # Unregistered or missing agent -> fail closed (§14, §15, §177 Vectors 1 & 4)
            self._audit(
                AuditEventType.POLICY_EVALUATED,
                action,
                tenant_id,
                actor="auth_service",
                data={
                    "decision": "DENIED",
                    "reason": "UNREGISTERED_AGENT",
                    "agent_id": action.agent_id,
                },
                trace_id=trace_id,
            )
            return PurchaseExecutionResult(
                action_id=action.action_id,
                tenant_id=tenant_id,
                status=ActionStatus.FAILED,
                decision=PolicyDecision.DENY,
                rejection_reason=f"Agent '{action.agent_id}' not found in tenant '{tenant_id}'",
            )

        try:
            self._auth_service.authorize_action(agent, action, tenant_id)
        except DomainError as err:
            self._audit(
                AuditEventType.POLICY_EVALUATED,
                action,
                tenant_id,
                actor="auth_service",
                data={"decision": "DENIED", "error": str(err)},
                trace_id=trace_id,
            )
            return PurchaseExecutionResult(
                action_id=action.action_id,
                tenant_id=tenant_id,
                status=ActionStatus.FAILED,
                decision=PolicyDecision.DENY,
                rejection_reason=f"Authorization rejected: {err}",
            )

        # 4. Commerce & Evidence Verification (§30, §32, §33, §177 Vectors 8 & 9)
        variant = None
        if self._variant_repo is not None:
            variant = self._variant_repo.get(tenant_id, variant_id)

        if variant is None:
            # Missing or unknown variant -> fail closed (§30, §177 Vector 8)
            self._audit(
                AuditEventType.POLICY_EVALUATED,
                action,
                tenant_id,
                actor="commerce_service",
                data={"decision": "DENIED", "reason": "VARIANT_NOT_FOUND"},
                trace_id=trace_id,
            )
            return PurchaseExecutionResult(
                action_id=action.action_id,
                tenant_id=tenant_id,
                status=ActionStatus.FAILED,
                decision=PolicyDecision.DENY,
                rejection_reason="Variant not found",
            )

        inventory = None
        if self._inventory_repo is not None:
            inventory = self._inventory_repo.get(tenant_id, variant_id)

        product = None
        if self._product_repo is not None:
            product = self._product_repo.get(tenant_id, variant.product_id)
            if product is None:
                self._audit(
                    AuditEventType.POLICY_EVALUATED,
                    action,
                    tenant_id,
                    actor="commerce_service",
                    data={"decision": "DENIED", "reason": "PRODUCT_NOT_FOUND"},
                    trace_id=trace_id,
                )
                return PurchaseExecutionResult(
                    action_id=action.action_id,
                    tenant_id=tenant_id,
                    status=ActionStatus.FAILED,
                    decision=PolicyDecision.DENY,
                    rejection_reason="Product not found",
                )
            if self._permissions_repo is not None:
                perms = self._permissions_repo.get(tenant_id, agent.agent_id)
                if perms is not None and not perms.allows_category(product.category):
                    self._audit(
                        AuditEventType.POLICY_EVALUATED,
                        action,
                        tenant_id,
                        actor="auth_service",
                        data={"decision": "DENIED", "category": product.category},
                        trace_id=trace_id,
                    )
                    return PurchaseExecutionResult(
                        action_id=action.action_id,
                        tenant_id=tenant_id,
                        status=ActionStatus.FAILED,
                        decision=PolicyDecision.DENY,
                        rejection_reason=f"Category '{product.category}' is not permitted for agent '{agent.agent_id}'",
                    )

        # Merchant verification (§30, §37, §177 Vector 9)
        merchant = None
        resolved_merchant_id = product.merchant_id if product is not None else None
        if self._merchant_repo is not None and resolved_merchant_id is not None:
            merchant = self._merchant_repo.get(tenant_id, resolved_merchant_id)
            if merchant is None:
                self._audit(
                    AuditEventType.POLICY_EVALUATED,
                    action,
                    tenant_id,
                    actor="merchant_verifier",
                    data={"decision": "DENIED", "reason": "MERCHANT_NOT_FOUND"},
                    trace_id=trace_id,
                )
                return PurchaseExecutionResult(
                    action_id=action.action_id,
                    tenant_id=tenant_id,
                    status=ActionStatus.FAILED,
                    decision=PolicyDecision.DENY,
                    rejection_reason=f"Merchant '{resolved_merchant_id}' not found in tenant '{tenant_id}'",
                )
            if not merchant.is_active or merchant.status != MerchantStatus.ACTIVE:
                self._audit(
                    AuditEventType.POLICY_EVALUATED,
                    action,
                    tenant_id,
                    actor="merchant_verifier",
                    data={"decision": "DENIED", "reason": f"MERCHANT_{merchant.status.value}"},
                    trace_id=trace_id,
                )
                return PurchaseExecutionResult(
                    action_id=action.action_id,
                    tenant_id=tenant_id,
                    status=ActionStatus.FAILED,
                    decision=PolicyDecision.DENY,
                    rejection_reason=f"Merchant '{resolved_merchant_id}' is {merchant.status.value} (not active)",
                )
            if not merchant.allowed_agent_purchase:
                self._audit(
                    AuditEventType.POLICY_EVALUATED,
                    action,
                    tenant_id,
                    actor="merchant_verifier",
                    data={"decision": "DENIED", "reason": "AGENT_PURCHASE_NOT_ALLOWED"},
                    trace_id=trace_id,
                )
                return PurchaseExecutionResult(
                    action_id=action.action_id,
                    tenant_id=tenant_id,
                    status=ActionStatus.FAILED,
                    decision=PolicyDecision.DENY,
                    rejection_reason=f"Merchant '{resolved_merchant_id}' does not allow autonomous agent purchases",
                )
            if (
                merchant.max_order_amount_minor is not None
                and action.amount is not None
                and action.amount.minor_units > merchant.max_order_amount_minor
            ):
                self._audit(
                    AuditEventType.POLICY_EVALUATED,
                    action,
                    tenant_id,
                    actor="merchant_verifier",
                    data={
                        "decision": "DENIED",
                        "reason": "MERCHANT_MAX_ORDER_EXCEEDED",
                        "max_order_minor": merchant.max_order_amount_minor,
                    },
                    trace_id=trace_id,
                )
                return PurchaseExecutionResult(
                    action_id=action.action_id,
                    tenant_id=tenant_id,
                    status=ActionStatus.FAILED,
                    decision=PolicyDecision.DENY,
                    rejection_reason=f"Order amount exceeds merchant max order limit of {merchant.max_order_amount_minor} minor units",
                )

        # Persist immutable catalog evidence observed during verification (§32)
        self._record_catalog_evidence(
            tenant_id=tenant_id,
            variant=variant,
            product=product,
            inventory=inventory,
            merchant_id=resolved_merchant_id,
        )

        expected_total = None
        if action.amount is not None:
            expected_total = variant.price.multiply(quantity)
        conflicts = EvidenceConflictDetector.detect_all_conflicts(
            tenant_id=tenant_id,
            resource_id=variant_id,
            asserted_price=action.amount,
            merchant_price=expected_total,
            asserted_available=None,
            actual_available=inventory.effective_available if inventory else 0,
            requested_qty=quantity,
        )
        if conflicts:
            self._audit(
                AuditEventType.CONFLICT_DETECTED,
                action,
                tenant_id,
                actor="conflict_detector",
                data={
                    "conflict_count": len(conflicts),
                    "first_conflict": conflicts[0].conflict_type.value,
                },
                trace_id=trace_id,
            )
            return PurchaseExecutionResult(
                action_id=action.action_id,
                tenant_id=tenant_id,
                status=ActionStatus.FAILED,
                decision=PolicyDecision.DENY,
                conflicts=conflicts,
                rejection_reason="Evidence conflict detected (price/inventory mismatch)",
            )

        # 5. Advisory Decision Intelligence (§28, §177 Vector 5, ADR-0015)
        decision_summary = None
        if self._decision_engine is not None:
            t0 = time.perf_counter()
            try:
                context = DecisionContext(
                    action_id=action.action_id,
                    tenant_id=tenant_id,
                    agent_id=action.agent_id,
                    amount=action.amount,
                    merchant_id=resolved_merchant_id,
                    category=action.resource.type,
                    product_title=product.name if product is not None else None,
                    product_description=product.description if product is not None else None,
                    merchant_name=merchant.name if merchant is not None else None,
                    user_prompt=action.intent.purpose,
                    protocol_text=action.intent.purpose,
                )
                decision_summary = self._decision_engine.evaluate(context)
            except Exception:
                # Advisory AI provider failure handled fail-closed (§2.4, §134, ADR-0015)
                logger.exception(
                    "Advisory decision engine failed; failing closed to fallback review",
                    extra={"action_id": action.action_id, "tenant_id": tenant_id},
                )
                decision_summary = Decision(
                    decision_id=f"dec_fb_{uuid.uuid4().hex[:16]}",
                    recommendation=DecisionRecommendation.REVIEW,
                    risk_level=RiskLevel.HIGH,
                    confidence=0.0,
                    fallback=True,
                    factors=(
                        DecisionFactor(
                            code="DECISION_ENGINE_EXCEPTION",
                            description="Advisory decision engine raised an exception",
                            weight=1.0,
                        ),
                    ),
                    model_provider="decision_engine_fallback",
                    model_version="fallback-v1",
                )
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            jev_data: dict[str, Any] = {
                "recommendation": decision_summary.recommendation.value,
                "risk_level": decision_summary.risk_level.value,
                "confidence": decision_summary.confidence,
                "model_version": decision_summary.model_version,
                "prompt_version": decision_summary.prompt_version,
                "tool_policy_version": decision_summary.tool_policy_version,
                "policy_version": decision_summary.policy_version,
                "latency_ms": latency_ms,
                "fallback": decision_summary.fallback,
                "factor_codes": [f.code for f in decision_summary.factors],
                "factors": [{"code": f.code, "weight": f.weight} for f in decision_summary.factors],
            }
            self._audit(
                AuditEventType.JEV_EVALUATED,
                action,
                tenant_id,
                actor=decision_summary.model_provider,
                data=jev_data,
                trace_id=trace_id,
            )

        # 6. Deterministic Spending Policy Evaluation (§18, §19)
        # Authoritative spending policy check
        limits = SpendingLimits(
            per_transaction_minor=200000,  # ₹2,000 autonomous ceiling (§5.1, §112)
            daily_minor=500000,  # ₹5,000 daily ceiling
            requires_approval_above_minor=200000,
        )
        if self._permissions_repo is not None and agent is not None:
            perms = self._permissions_repo.get(tenant_id, agent.agent_id)
            if perms is not None:
                limits = perms.limits

        if action.amount is None:
            return PurchaseExecutionResult(
                action_id=action.action_id,
                tenant_id=tenant_id,
                status=ActionStatus.FAILED,
                decision=PolicyDecision.DENY,
                rejection_reason="Action has no amount specified",
            )

        policy_only_result, combined_result = self._check_and_allocate_daily_spend(
            tenant_id=tenant_id,
            agent_id=action.agent_id,
            amount=action.amount,
            limits=limits,
            advisory=decision_summary,
            allocation_id=action.action_id,
            execution_claim=execution_claim,
        )
        self._audit_policy_or_release(
            action,
            tenant_id,
            combined_result,
            data={
                "decision": combined_result.decision.value,
                "policy_only_decision": policy_only_result.decision.value,
                "combined_decision": combined_result.decision.value,
                "requires_approval": combined_result.requires_approval,
            },
            trace_id=trace_id,
        )

        if combined_result.decision is PolicyDecision.DENY:
            reason_msg = (
                combined_result.reasons[0].message
                if combined_result.reasons
                else "Policy limit exceeded"
            )
            return PurchaseExecutionResult(
                action_id=action.action_id,
                tenant_id=tenant_id,
                status=ActionStatus.FAILED,
                decision=PolicyDecision.DENY,
                decision_summary=decision_summary,
                rejection_reason=reason_msg,
            )

        # 7. Human Approval Gating if REVIEW required (§20)
        if combined_result.decision is PolicyDecision.REVIEW:
            if execution_claim is not None:
                execution_claim.effects()
            reason_msg = (
                combined_result.reasons[-1].message
                if combined_result.reasons
                else "Amount exceeds autonomous threshold; awaiting human review"
            )
            approval = self._approval_service.create_approval(
                action=action,
                tenant_id=tenant_id,
                reason=reason_msg,
                merchant_id=(
                    merchant.merchant_id
                    if merchant
                    else (resolved_merchant_id or action.resource.id)
                ),
            )
            if self._idempotency_store is not None:
                self._save_execution_result(
                    tenant_id,
                    execution_claim,
                    IdempotencyRecord(
                        key=idempotency_key,
                        tenant_id=tenant_id,
                        operation_type="purchase",
                        request_hash=action.action_id,
                        result_data={
                            "approval_id": approval.approval_id,
                            "status": ActionStatus.AWAITING_APPROVAL.value,
                            "decision": PolicyDecision.REVIEW.value,
                            "amount_minor": action.amount.minor_units,
                            "currency": action.amount.currency,
                            "action_id": action.action_id,
                            "request_fingerprint": self._idempotency_fingerprint(
                                action, "purchase", variant_id=variant_id, quantity=quantity
                            ),
                        },
                    ),
                )
            self._audit(
                AuditEventType.APPROVAL_REQUESTED,
                action,
                tenant_id,
                actor="system",
                data={"approval_id": approval.approval_id, "amount": str(action.amount)},
                trace_id=trace_id,
            )
            return PurchaseExecutionResult(
                action_id=action.action_id,
                tenant_id=tenant_id,
                status=ActionStatus.AWAITING_APPROVAL,
                decision=PolicyDecision.REVIEW,
                approval=approval,
                decision_summary=decision_summary,
            )

        if combined_result.decision is not PolicyDecision.ALLOW:
            return PurchaseExecutionResult(
                action_id=action.action_id,
                tenant_id=tenant_id,
                status=ActionStatus.FAILED,
                decision=combined_result.decision,
                decision_summary=decision_summary,
                rejection_reason="Action policy evaluation did not allow execution",
            )

        # 8. Execution Pipeline (PolicyDecision.ALLOW)
        resolved_m_id = (
            merchant.merchant_id if merchant else (resolved_merchant_id or action.resource.id)
        )
        try:
            return self._execute_order_and_payment_pipeline(
                action=action,
                tenant_id=tenant_id,
                variant_id=variant_id,
                quantity=quantity,
                decision_summary=decision_summary,
                merchant_id=resolved_m_id,
                idempotency_key=idempotency_key or f"idem_{action.action_id}",
                trace_id=trace_id,
                execution_claim=execution_claim,
            )
        except Exception:
            if execution_claim is not None:
                raise
            if action.amount is not None:
                self._release_daily_spend(
                    tenant_id,
                    action.agent_id,
                    action.amount.minor_units,
                    allocation_id=action.action_id,
                )
            raise

    def _execute_order_and_payment_pipeline(
        self,
        action: ActionRequest,
        tenant_id: str,
        variant_id: str,
        quantity: int,
        decision_summary: Decision | None = None,
        approval: Approval | None = None,
        merchant_id: str | None = None,
        idempotency_key: str | None = None,
        trace_id: str | None = None,
        *,
        execution_claim: ExecutionClaim | None = None,
    ) -> PurchaseExecutionResult:
        if action.amount is None:
            return PurchaseExecutionResult(
                action_id=action.action_id,
                tenant_id=tenant_id,
                status=ActionStatus.FAILED,
                decision=PolicyDecision.DENY,
                rejection_reason="Amount missing",
            )

        effective_merchant_id = merchant_id or action.resource.id
        if execution_claim is not None:
            execution_claim.effects()

        # 1. Atomic Inventory Reservation (§44)
        if self._inventory_repo is not None:
            try:
                self._inventory_repo.reserve(tenant_id, variant_id, quantity)
            except InsufficientInventoryError as err:
                self._release_daily_spend(
                    tenant_id,
                    action.agent_id,
                    action.amount.minor_units,
                    allocation_id=action.action_id,
                )
                return PurchaseExecutionResult(
                    action_id=action.action_id,
                    tenant_id=tenant_id,
                    status=ActionStatus.FAILED,
                    decision=PolicyDecision.DENY,
                    rejection_reason=str(err),
                )

        # 2. Payment Execution (§39, §41)
        # Fail closed when no provider is wired: an order must never be
        # CONFIRMED without a PaymentAttempt (§2.4, §41).
        if self._payment_provider is None:
            if self._inventory_repo is not None:
                try:
                    self._inventory_repo.release(tenant_id, variant_id, quantity)
                except Exception:
                    logger.exception(
                        "Inventory compensation failed after missing payment provider",
                        extra={
                            "action_id": action.action_id,
                            "tenant_id": tenant_id,
                            "variant_id": variant_id,
                        },
                    )
            self._release_daily_spend(
                tenant_id,
                action.agent_id,
                action.amount.minor_units,
                allocation_id=action.action_id,
            )
            self._audit(
                AuditEventType.ORDER_CANCELLED,
                action,
                tenant_id,
                actor="order_service",
                data={"reason": "Payment provider not configured"},
                trace_id=trace_id,
            )
            return PurchaseExecutionResult(
                action_id=action.action_id,
                tenant_id=tenant_id,
                status=ActionStatus.FAILED,
                decision=PolicyDecision.DENY,
                rejection_reason="Payment provider not configured",
            )

        payment_attempt = None
        if self._payment_provider is not None:
            idem_key = idempotency_key or f"idem_{action.action_id}"
            try:
                if execution_claim is not None:
                    execution_claim.dispatch()
                payment_attempt = self._payment_provider.create_payment(
                    tenant_id=tenant_id,
                    intent_id=f"intent_{action.action_id}",
                    amount=action.amount,
                    idempotency_key=idem_key,
                )
            except Exception as exc:
                if execution_claim is not None:
                    raise
                self._release_daily_spend(
                    tenant_id,
                    action.agent_id,
                    action.amount.minor_units,
                    allocation_id=action.action_id,
                )
                # SAGA COMPENSATION: Release reserved inventory on payment creation failure (§44)
                if self._inventory_repo is not None:
                    try:
                        self._inventory_repo.release(tenant_id, variant_id, quantity)
                    except Exception:
                        logger.exception(
                            "Inventory compensation failed after payment creation failure",
                            extra={
                                "action_id": action.action_id,
                                "tenant_id": tenant_id,
                                "variant_id": variant_id,
                            },
                        )
                self._audit(
                    AuditEventType.ORDER_CANCELLED,
                    action,
                    tenant_id,
                    actor="order_service",
                    data={"reason": f"Payment creation failed: {exc}"},
                    trace_id=trace_id,
                )
                raise

            # A provider may return the prior attempt for a reused provider key.
            # That is a valid provider-level replay only for the same intent;
            # otherwise it is a conflicting application request, and this call's
            # independent inventory reservation must be compensated.
            expected_intent_id = f"intent_{action.action_id}"
            if payment_attempt.intent_id != expected_intent_id:
                if execution_claim is not None:
                    raise IdempotencyConflictError(
                        "Payment idempotency key is already bound to another action intent"
                    )
                if self._inventory_repo is not None:
                    try:
                        self._inventory_repo.release(tenant_id, variant_id, quantity)
                    except Exception:
                        logger.exception(
                            "Inventory compensation failed after payment intent conflict",
                            extra={
                                "action_id": action.action_id,
                                "tenant_id": tenant_id,
                                "variant_id": variant_id,
                            },
                        )
                raise IdempotencyConflictError(
                    "Payment idempotency key is already bound to another action intent"
                )

            if execution_claim is not None:
                execution_claim.bind_payment(payment_attempt.attempt_id)
            self._daily_spend_ledger.bind_payment(
                tenant_id, action.action_id, payment_attempt.attempt_id
            )
            if self._payment_repo is not None:
                self._payment_repo.save(tenant_id, payment_attempt)

            # Persist provider transaction mapping (§39, §41, §49)
            if self._provider_mapping_repo is not None:
                prov_payment_id = payment_attempt.provider_payment_id or payment_attempt.attempt_id
                mapping = ProviderTransactionMapping(
                    mapping_id=f"map_{uuid.uuid4().hex[:16]}",
                    tenant_id=tenant_id,
                    attempt_id=payment_attempt.attempt_id,
                    provider=payment_attempt.provider,
                    provider_payment_id=prov_payment_id,
                )
                self._provider_mapping_repo.save(mapping)
                if (
                    payment_attempt.provider_payment_id
                    and payment_attempt.provider_payment_id != payment_attempt.attempt_id
                ):
                    alt_mapping = ProviderTransactionMapping(
                        mapping_id=f"map_{uuid.uuid4().hex[:16]}",
                        tenant_id=tenant_id,
                        attempt_id=payment_attempt.attempt_id,
                        provider=payment_attempt.provider,
                        provider_payment_id=payment_attempt.attempt_id,
                    )
                    self._provider_mapping_repo.save(alt_mapping)

            self._audit(
                AuditEventType.PAYMENT_CREATED,
                action,
                tenant_id,
                actor="payment_provider",
                data={
                    "payment_id": payment_attempt.attempt_id,
                    "status": payment_attempt.status.value,
                    "amount": str(action.amount),
                },
                trace_id=trace_id,
            )

            # Check payment success
            if payment_attempt.status in (PaymentStatus.DECLINED, PaymentStatus.FAILED):
                self._release_daily_spend(
                    tenant_id,
                    action.agent_id,
                    action.amount.minor_units,
                    allocation_id=action.action_id,
                )
                # SAGA COMPENSATION: Release reserved inventory (§44)
                if self._inventory_repo is not None:
                    self._inventory_repo.release(tenant_id, variant_id, quantity)

                self._audit(
                    AuditEventType.PAYMENT_FAILED,
                    action,
                    tenant_id,
                    actor="payment_provider",
                    data={
                        "payment_id": payment_attempt.attempt_id,
                        "status": payment_attempt.status.value,
                    },
                    trace_id=trace_id,
                )

                cancelled_order = Order(
                    order_id=f"ord_{uuid.uuid4().hex[:16]}",
                    tenant_id=tenant_id,
                    merchant_id=effective_merchant_id,
                    buyer_id=action.principal_id,
                    agent_id=action.agent_id,
                    variant_id=variant_id,
                    quantity=quantity,
                    total_amount=action.amount,
                    status=OrderStatus.CANCELLED,
                    payment_attempt_id=payment_attempt.attempt_id,
                    cancellation_reason="Payment declined",
                )
                if self._order_repo is not None:
                    self._order_repo.save(tenant_id, cancelled_order)

                self._audit(
                    AuditEventType.ORDER_CANCELLED,
                    action,
                    tenant_id,
                    actor="order_service",
                    data={"order_id": cancelled_order.order_id, "reason": "Payment declined"},
                    trace_id=trace_id,
                )

                if self._idempotency_store is not None and idempotency_key is not None:
                    self._save_execution_result(
                        tenant_id,
                        execution_claim,
                        IdempotencyRecord(
                            key=idempotency_key,
                            tenant_id=tenant_id,
                            operation_type="purchase",
                            request_hash=action.action_id,
                            result_data={
                                "order_id": cancelled_order.order_id,
                                "payment_id": payment_attempt.attempt_id,
                                "status": "FAILED",
                                "decision": PolicyDecision.ALLOW.value,
                                "amount_minor": action.amount.minor_units,
                                "currency": action.amount.currency,
                                "action_id": action.action_id,
                                "approval_id": approval.approval_id
                                if approval is not None
                                else None,
                                "request_fingerprint": self._idempotency_fingerprint(
                                    action,
                                    "purchase",
                                    variant_id=variant_id,
                                    quantity=quantity,
                                    approval_id=(
                                        approval.approval_id if approval is not None else None
                                    ),
                                ),
                            },
                        ),
                    )

                return PurchaseExecutionResult(
                    action_id=action.action_id,
                    tenant_id=tenant_id,
                    status=ActionStatus.FAILED,
                    decision=PolicyDecision.ALLOW,
                    order=cancelled_order,
                    payment=payment_attempt,
                    rejection_reason="Payment was declined by provider",
                )

            if payment_attempt.status is PaymentStatus.UNKNOWN:
                # Timeout state - fails closed awaiting reconciliation (§43)
                self._audit(
                    AuditEventType.PAYMENT_UNKNOWN,
                    action,
                    tenant_id,
                    actor="payment_provider",
                    data={"payment_id": payment_attempt.attempt_id, "status": "UNKNOWN"},
                    trace_id=trace_id,
                )

                # Persist a pending order below so provider reconciliation can finish the saga.

        # 3. Order Creation and Confirmation (§41)
        payment_pending = payment_attempt.status in (
            PaymentStatus.CREATED,
            PaymentStatus.PENDING,
            PaymentStatus.UNKNOWN,
        )
        execution_status = (
            ActionStatus.FAILED
            if payment_attempt.status is PaymentStatus.UNKNOWN
            else ActionStatus.EXECUTING
            if payment_pending
            else ActionStatus.COMPLETED
        )
        order_id = f"ord_{uuid.uuid4().hex[:16]}"
        order = Order(
            order_id=order_id,
            tenant_id=tenant_id,
            merchant_id=effective_merchant_id,
            buyer_id=action.principal_id,
            agent_id=action.agent_id,
            variant_id=variant_id,
            quantity=quantity,
            total_amount=action.amount,
            status=OrderStatus.PENDING_PAYMENT if payment_pending else OrderStatus.CONFIRMED,
            payment_attempt_id=payment_attempt.attempt_id,
        )

        if self._order_repo is not None:
            try:
                self._order_repo.save(tenant_id, order)
            except Exception as exc:
                if execution_claim is not None:
                    self._compensate_captured_execution(
                        execution_claim,
                        action,
                        payment_attempt,
                        [order],
                        f"Order persistence failed after payment capture: {exc}",
                        trace_id,
                        approval=approval,
                    )
                    raise
                self._release_daily_spend(
                    tenant_id,
                    action.agent_id,
                    action.amount.minor_units,
                    allocation_id=action.action_id,
                )
                # SAGA COMPENSATION: Trigger refund if payment was captured and release inventory (§44)
                if payment_attempt.status is PaymentStatus.CAPTURED:
                    try:
                        self._payment_provider.refund(
                            tenant_id=tenant_id,
                            attempt_id=payment_attempt.attempt_id,
                            amount=action.amount,
                            reason="Order persistence failure compensation",
                        )
                    except Exception:
                        logger.exception(
                            "Payment refund compensation failed after order persistence failure",
                            extra={
                                "action_id": action.action_id,
                                "tenant_id": tenant_id,
                                "attempt_id": payment_attempt.attempt_id,
                            },
                        )
                if self._inventory_repo is not None:
                    self._inventory_repo.release(tenant_id, variant_id, quantity)
                self._audit(
                    AuditEventType.ORDER_CANCELLED,
                    action,
                    tenant_id,
                    actor="order_service",
                    data={
                        "order_id": order.order_id,
                        "reason": f"Order persistence failed after payment capture: {exc}",
                    },
                    trace_id=trace_id,
                )
                raise

        self._audit(
            AuditEventType.ORDER_CREATED,
            action,
            tenant_id,
            actor="order_service",
            data={"order_id": order.order_id, "status": order.status.value},
            trace_id=trace_id,
        )

        # 4. Save Idempotency record (§42)
        if self._idempotency_store is not None and idempotency_key is not None:
            self._save_execution_result(
                tenant_id,
                execution_claim,
                IdempotencyRecord(
                    key=idempotency_key,
                    tenant_id=tenant_id,
                    operation_type="purchase",
                    request_hash=action.action_id,
                    result_data={
                        "order_id": order.order_id,
                        "payment_id": payment_attempt.attempt_id,
                        "status": execution_status.value,
                        "decision": PolicyDecision.ALLOW.value,
                        "amount_minor": action.amount.minor_units,
                        "currency": action.amount.currency,
                        "action_id": action.action_id,
                        "approval_id": approval.approval_id if approval is not None else None,
                        "request_fingerprint": self._idempotency_fingerprint(
                            action,
                            "purchase",
                            variant_id=variant_id,
                            quantity=quantity,
                            approval_id=(approval.approval_id if approval is not None else None),
                        ),
                    },
                ),
            )

        # Daily spend was already pre-allocated prior to payment dispatch (§18, §19, VULN-04).

        return PurchaseExecutionResult(
            action_id=action.action_id,
            tenant_id=tenant_id,
            status=execution_status,
            decision=PolicyDecision.ALLOW,
            order=order,
            payment=payment_attempt,
            approval=approval,
            decision_summary=decision_summary,
            rejection_reason=(
                "Payment gateway timeout; pending reconciliation"
                if payment_attempt.status is PaymentStatus.UNKNOWN
                else None
            ),
        )

    def execute_approved_purchase(
        self,
        approval_id: str,
        action: ActionRequest,
        tenant_id: str,
        variant_id: str,
        quantity: int = 1,
        idempotency_key: str | None = None,
        trace_id: str | None = None,
    ) -> PurchaseExecutionResult:
        key = idempotency_key or f"idem_{action.action_id}"
        self._prevalidate_uncached_approval(
            approval_id, action, tenant_id, key, variant_id=variant_id
        )
        with self._execution_scope(
            action,
            tenant_id,
            key,
            "purchase",
            self._idempotency_fingerprint(
                action,
                "purchase",
                variant_id=variant_id,
                quantity=quantity,
                approval_id=approval_id,
            ),
            approval_id=approval_id,
        ) as claim:
            result = self._execute_approved_purchase(
                approval_id,
                action,
                tenant_id,
                variant_id,
                quantity,
                key,
                trace_id,
                execution_claim=claim,
            )
            self._complete_execution(claim, result, action, approval_id)
            return result

    def _execute_approved_purchase(
        self,
        approval_id: str,
        action: ActionRequest,
        tenant_id: str,
        variant_id: str,
        quantity: int = 1,
        idempotency_key: str | None = None,
        trace_id: str | None = None,
        *,
        execution_claim: ExecutionClaim | None = None,
    ) -> PurchaseExecutionResult:
        """Execute a purchase that was previously approved by a human (§20)."""
        if self._approval_repo is None:
            raise InvalidCommerceError("Approval repository not configured")

        idempotency_key = idempotency_key or f"idem_{action.action_id}"

        # 0. Idempotency Check BEFORE state mutation (§42, B-IDEM-01, B-IDEM-02)
        if self._idempotency_store is not None:
            existing = self._idempotency_store.get(tenant_id, idempotency_key)
            if existing is not None:
                continue_approved_execution = self._validate_cached_idempotency_request(
                    existing,
                    action,
                    idempotency_key,
                    "purchase",
                    self._idempotency_fingerprint(
                        action,
                        "purchase",
                        variant_id=variant_id,
                        quantity=quantity,
                        approval_id=approval_id,
                    ),
                    approval_id=approval_id,
                    allow_approval_transition=True,
                    pending_request_fingerprint=self._idempotency_fingerprint(
                        action, "purchase", variant_id=variant_id, quantity=quantity
                    ),
                    fingerprint_with_stored_amount=self._fingerprint_with_cached_amount(
                        existing,
                        action,
                        "purchase",
                        variant_id=variant_id,
                        quantity=quantity,
                    ),
                    legacy_request_matches=self._legacy_single_request_matches(
                        existing, action, variant_id, quantity, approval_id
                    ),
                )

                if not continue_approved_execution:
                    cached_order = None
                    order_id = existing.result_data.get("order_id")
                    if order_id and self._order_repo is not None:
                        cached_order = self._order_repo.get(tenant_id, order_id)
                    cached_payment = None
                    payment_id = existing.result_data.get("payment_id")
                    if payment_id and self._payment_repo is not None:
                        cached_payment = self._payment_repo.get(tenant_id, payment_id)
                    status_raw = existing.result_data.get("status", "COMPLETED")
                    try:
                        cached_status = ActionStatus(status_raw)
                    except ValueError:
                        cached_status = ActionStatus.COMPLETED
                    decision_raw = existing.result_data.get("decision", "ALLOW")
                    try:
                        cached_decision = PolicyDecision(decision_raw)
                    except ValueError:
                        cached_decision = PolicyDecision.ALLOW
                    cached_approval = None
                    cached_approval_id = existing.result_data.get("approval_id")
                    if cached_approval_id is not None and self._approval_repo is not None:
                        cached_approval = self._approval_repo.get(
                            tenant_id, str(cached_approval_id)
                        )
                    if cached_status is ActionStatus.AWAITING_APPROVAL and cached_approval is None:
                        raise self._idempotency_conflict(
                            idempotency_key, "pending approval record is missing"
                        )
                    return PurchaseExecutionResult(
                        action_id=action.action_id,
                        tenant_id=tenant_id,
                        status=self._settled_replay_status(
                            cached_status, cached_payment, [cached_order] if cached_order else []
                        ),
                        decision=cached_decision,
                        order=cached_order,
                        payment=cached_payment,
                        approval=cached_approval,
                    )

        # 1. Fetch and verify the approval WITHOUT consuming it (§20).
        # Lifecycle, category, price, inventory, and merchant revalidation
        # (steps 3-5 below) run BEFORE the single-use consume, so transient
        # drift or revocation fails without burning the human approval.
        # The atomic consume happens immediately before execution (step 6).
        resolved_merchant_id = self._resolve_action_merchant_id(tenant_id, action, variant_id)
        pre_appr = self._approval_repo.get(tenant_id, approval_id)
        if pre_appr is None:
            raise InvalidCommerceError(
                f"Approval '{approval_id}' not found in tenant '{tenant_id}'"
            )
        if pre_appr.status == ApprovalStatus.CONSUMED:
            raise ApprovalAlreadyConsumedError(
                f"Approval '{approval_id}' has already been consumed"
            )
        if not pre_appr.is_approved:
            raise ApprovalBindingMismatchError(
                f"Approval is in status '{pre_appr.status.value}', not APPROVED"
            )
        self._approval_service.verify_binding(pre_appr, action, merchant_id=resolved_merchant_id)
        # Candidate approval used for revalidation; the atomic consume in
        # step 6 rebinds `consumed_approval` to the CONSUMED record.
        consumed_approval = pre_appr

        # 3. Agent Identity & Lifecycle validation (§14, §15, §16, §177 Vectors 1 & 4, B-AUTH-02)
        agent = None
        if self._agent_repo is not None:
            agent = self._agent_repo.get(tenant_id, action.agent_id)

        if agent is None:
            self._audit(
                AuditEventType.POLICY_EVALUATED,
                action,
                tenant_id,
                actor="auth_service",
                data={
                    "decision": "DENIED",
                    "reason": "UNREGISTERED_AGENT",
                    "agent_id": action.agent_id,
                },
                trace_id=trace_id,
            )
            return PurchaseExecutionResult(
                action_id=action.action_id,
                tenant_id=tenant_id,
                status=ActionStatus.FAILED,
                decision=PolicyDecision.DENY,
                rejection_reason=f"Agent '{action.agent_id}' not found in tenant '{tenant_id}'",
            )

        try:
            self._auth_service.authorize_action(agent, action, tenant_id)
        except DomainError as err:
            self._audit(
                AuditEventType.POLICY_EVALUATED,
                action,
                tenant_id,
                actor="auth_service",
                data={"decision": "DENIED", "error": str(err)},
                trace_id=trace_id,
            )
            return PurchaseExecutionResult(
                action_id=action.action_id,
                tenant_id=tenant_id,
                status=ActionStatus.FAILED,
                decision=PolicyDecision.DENY,
                rejection_reason=f"Authorization rejected: {err}",
            )

        # 4. Commerce & Evidence Verification & Drift Detection (§30, §32, §33, §177 Vectors 8 & 12, B-DRIFT-01)
        variant = None
        if self._variant_repo is not None:
            variant = self._variant_repo.get(tenant_id, variant_id)

        if variant is None:
            self._audit(
                AuditEventType.POLICY_EVALUATED,
                action,
                tenant_id,
                actor="commerce_service",
                data={"decision": "DENIED", "reason": "VARIANT_NOT_FOUND"},
                trace_id=trace_id,
            )
            return PurchaseExecutionResult(
                action_id=action.action_id,
                tenant_id=tenant_id,
                status=ActionStatus.FAILED,
                decision=PolicyDecision.DENY,
                rejection_reason="Variant not found",
            )

        product = None
        if self._product_repo is not None:
            product = self._product_repo.get(tenant_id, variant.product_id)
            if product is None:
                self._audit(
                    AuditEventType.POLICY_EVALUATED,
                    action,
                    tenant_id,
                    actor="commerce_service",
                    data={"decision": "DENIED", "reason": "PRODUCT_NOT_FOUND"},
                    trace_id=trace_id,
                )
                return PurchaseExecutionResult(
                    action_id=action.action_id,
                    tenant_id=tenant_id,
                    status=ActionStatus.FAILED,
                    decision=PolicyDecision.DENY,
                    rejection_reason="Product not found",
                )
            if self._permissions_repo is not None:
                perms = self._permissions_repo.get(tenant_id, agent.agent_id)
                if perms is not None and not perms.allows_category(product.category):
                    self._audit(
                        AuditEventType.POLICY_EVALUATED,
                        action,
                        tenant_id,
                        actor="auth_service",
                        data={"decision": "DENIED", "category": product.category},
                        trace_id=trace_id,
                    )
                    return PurchaseExecutionResult(
                        action_id=action.action_id,
                        tenant_id=tenant_id,
                        status=ActionStatus.FAILED,
                        decision=PolicyDecision.DENY,
                        rejection_reason=f"Category '{product.category}' is not permitted for agent '{agent.agent_id}'",
                    )

        inventory = None
        if self._inventory_repo is not None:
            inventory = self._inventory_repo.get(tenant_id, variant_id)

        expected_total = None
        if action.amount is not None:
            expected_total = variant.price.multiply(quantity)
        conflicts = EvidenceConflictDetector.detect_all_conflicts(
            tenant_id=tenant_id,
            resource_id=variant_id,
            asserted_price=action.amount,
            merchant_price=expected_total,
            asserted_available=None,
            actual_available=inventory.effective_available if inventory else 0,
            requested_qty=quantity,
        )
        if conflicts:
            self._audit(
                AuditEventType.CONFLICT_DETECTED,
                action,
                tenant_id,
                actor="conflict_detector",
                data={
                    "conflict_count": len(conflicts),
                    "first_conflict": conflicts[0].conflict_type.value,
                },
                trace_id=trace_id,
            )
            return PurchaseExecutionResult(
                action_id=action.action_id,
                tenant_id=tenant_id,
                status=ActionStatus.FAILED,
                decision=PolicyDecision.DENY,
                conflicts=conflicts,
                rejection_reason="Evidence conflict detected (price/inventory mismatch)",
            )

        # 5. Merchant verification for approved purchase (§2.4, §20, §30, §177 Vector 9)
        target_merchant_id = consumed_approval.binding.merchant_id
        if self._merchant_repo is not None:
            merchant = None
            if target_merchant_id:
                merchant = self._merchant_repo.get(tenant_id, target_merchant_id)
            if merchant is None and product is not None and product.merchant_id:
                merchant = self._merchant_repo.get(tenant_id, product.merchant_id)
            elif merchant is None and self._product_repo is not None:
                p = (
                    self._product_repo.get(tenant_id, target_merchant_id)
                    if target_merchant_id
                    else None
                )
                if p is None and self._variant_repo is not None:
                    v = self._variant_repo.get(tenant_id, variant_id)
                    if v is not None:
                        p = self._product_repo.get(tenant_id, v.product_id)
                if p is not None and p.merchant_id:
                    merchant = self._merchant_repo.get(tenant_id, p.merchant_id)

            if target_merchant_id or merchant is not None:
                if (
                    merchant is None
                    or not merchant.is_active
                    or merchant.status != MerchantStatus.ACTIVE
                ):
                    self._audit(
                        AuditEventType.POLICY_EVALUATED,
                        action,
                        tenant_id,
                        actor="merchant_verifier",
                        data={
                            "decision": "DENIED",
                            "reason": f"MERCHANT_{merchant.status.value}"
                            if merchant
                            else "MERCHANT_NOT_FOUND",
                        },
                        trace_id=trace_id,
                    )
                    return PurchaseExecutionResult(
                        action_id=action.action_id,
                        tenant_id=tenant_id,
                        status=ActionStatus.FAILED,
                        decision=PolicyDecision.DENY,
                        rejection_reason=f"Merchant '{target_merchant_id}' is not active",
                    )
                if not merchant.allowed_agent_purchase:
                    self._audit(
                        AuditEventType.POLICY_EVALUATED,
                        action,
                        tenant_id,
                        actor="merchant_verifier",
                        data={"decision": "DENIED", "reason": "AGENT_PURCHASE_NOT_ALLOWED"},
                        trace_id=trace_id,
                    )
                    return PurchaseExecutionResult(
                        action_id=action.action_id,
                        tenant_id=tenant_id,
                        status=ActionStatus.FAILED,
                        decision=PolicyDecision.DENY,
                        rejection_reason=f"Merchant '{target_merchant_id}' does not allow autonomous agent purchases",
                    )
                if (
                    merchant.max_order_amount_minor is not None
                    and action.amount is not None
                    and action.amount.minor_units > merchant.max_order_amount_minor
                ):
                    self._audit(
                        AuditEventType.POLICY_EVALUATED,
                        action,
                        tenant_id,
                        actor="merchant_verifier",
                        data={
                            "decision": "DENIED",
                            "reason": "MERCHANT_MAX_ORDER_EXCEEDED",
                            "max_order_minor": merchant.max_order_amount_minor,
                        },
                        trace_id=trace_id,
                    )
                    return PurchaseExecutionResult(
                        action_id=action.action_id,
                        tenant_id=tenant_id,
                        status=ActionStatus.FAILED,
                        decision=PolicyDecision.DENY,
                        rejection_reason=f"Order amount exceeds merchant max order limit of {merchant.max_order_amount_minor} minor units",
                    )

        # 6. Atomic check-and-consume AFTER revalidation (§20, §177 Vector 10)
        # to prevent TOCTOU race and approval burn on transient drift.
        if execution_claim is not None:
            execution_claim.effects()
        with self._approval_lock:
            if hasattr(self._approval_repo, "atomic_consume"):
                consumed_approval = self._approval_repo.atomic_consume(tenant_id, approval_id)
            else:
                approval = self._approval_repo.get(tenant_id, approval_id)
                if approval is None:
                    raise InvalidCommerceError(
                        f"Approval '{approval_id}' not found in tenant '{tenant_id}'"
                    )
                if approval.status == ApprovalStatus.CONSUMED:
                    raise ApprovalAlreadyConsumedError(
                        f"Approval '{approval_id}' has already been consumed"
                    )
                if not approval.is_approved:
                    raise ApprovalBindingMismatchError(
                        f"Approval is in status '{approval.status.value}', not APPROVED"
                    )
                consumed_approval = approval.consume()
                self._approval_repo.save(tenant_id, consumed_approval)

        # 6b. Strict binding verification on the consumed record (§0.4, §20)
        self._approval_service.verify_binding(
            consumed_approval, action, merchant_id=resolved_merchant_id
        )

        # Persist immutable catalog evidence observed during re-verification (§32)
        self._record_catalog_evidence(
            tenant_id=tenant_id,
            variant=variant,
            product=product,
            inventory=inventory,
            merchant_id=consumed_approval.binding.merchant_id
            or (product.merchant_id if product is not None else None),
        )

        self._audit(
            AuditEventType.APPROVAL_GRANTED,
            action,
            tenant_id,
            actor=consumed_approval.approver_id or "human_approver",
            data={"approval_id": approval_id},
            trace_id=trace_id,
        )

        if action.amount is not None:
            self._allocate_daily_spend(
                tenant_id,
                action.agent_id,
                action.amount.minor_units,
                allocation_id=action.action_id,
            )
        try:
            return self._execute_order_and_payment_pipeline(
                action=action,
                tenant_id=tenant_id,
                variant_id=variant_id,
                quantity=quantity,
                approval=consumed_approval,
                merchant_id=consumed_approval.binding.merchant_id,
                idempotency_key=idempotency_key,
                trace_id=trace_id,
                execution_claim=execution_claim,
            )
        except Exception:
            if execution_claim is not None:
                raise
            if action.amount is not None:
                self._release_daily_spend(
                    tenant_id,
                    action.agent_id,
                    action.amount.minor_units,
                    allocation_id=action.action_id,
                )
            raise

    # ------------------------------------------------------------------
    # Multi-item cart (§38, ADR-0006)
    # ------------------------------------------------------------------

    @staticmethod
    def _build_cart_action(
        action_id: str,
        action: str,
        tenant_id: str,
        principal_id: str,
        agent_id: str,
        cart_id: str,
        amount: Money | None = None,
    ) -> ActionRequest:
        """Build the canonical ActionRequest for a cart operation (ADR-0006)."""
        return ActionRequest(
            action_id=action_id,
            tenant_id=tenant_id,
            principal_id=principal_id,
            agent_id=agent_id,
            domain="commerce",
            action=action,
            resource=ResourceRef(type="cart", id=cart_id),
            requested_at=datetime.now(UTC),
            intent=Intent(purpose="cart"),
            amount=amount,
        )

    def _load_cart_or_fail(self, tenant_id: str, cart_id: str) -> Cart:
        if self._cart_repo is None:
            raise InvalidCommerceError("Cart repository not configured")
        cart = self._cart_repo.get(tenant_id, cart_id)
        if cart is None:
            raise InvalidCommerceError(f"Cart '{cart_id}' not found in tenant '{tenant_id}'")
        return cart

    def create_cart(
        self,
        tenant_id: str,
        agent_id: str,
        principal_id: str,
        trace_id: str | None = None,
    ) -> Cart:
        """Create an empty single-merchant cart for an authorized agent (ADR-0006)."""
        if self._cart_repo is None:
            raise InvalidCommerceError("Cart repository not configured")

        cart_id = f"cart_{uuid.uuid4().hex[:16]}"
        action = self._build_cart_action(
            action_id=f"act_{uuid.uuid4().hex[:12]}",
            action="cart",
            tenant_id=tenant_id,
            principal_id=principal_id,
            agent_id=agent_id,
            cart_id=cart_id,
        )

        agent = None
        if self._agent_repo is not None:
            agent = self._agent_repo.get(tenant_id, agent_id)
        if agent is None:
            raise InvalidIdentityError(f"Agent '{agent_id}' not found in tenant '{tenant_id}'")

        self._auth_service.authorize_action(agent, action, tenant_id)

        cart = Cart(
            cart_id=cart_id,
            tenant_id=tenant_id,
            principal_id=principal_id,
            agent_id=agent_id,
        )
        self._cart_repo.save(tenant_id, cart)
        self._audit(
            AuditEventType.ACTION_REQUESTED,
            action,
            tenant_id,
            actor=agent_id,
            data={"action": "cart_create", "cart_id": cart_id},
            trace_id=trace_id,
        )
        return cart

    def add_cart_item(
        self,
        tenant_id: str,
        cart_id: str,
        variant_id: str,
        quantity: int = 1,
        trace_id: str | None = None,
    ) -> Cart:
        """Add (or merge) a line item on an ACTIVE cart (ADR-0006).

        The variant's merchant must match the merchant already bound to the cart;
        mixing merchants fails closed.
        """
        if self._cart_repo is None:
            raise InvalidCommerceError("Cart repository not configured")

        with self._cart_checkout_lock(tenant_id, cart_id):
            cart = self._load_cart_or_fail(tenant_id, cart_id)
            if cart.status is not CartStatus.ACTIVE:
                raise InvalidCommerceError(
                    f"Cannot modify cart '{cart_id}' in status '{cart.status.value}'; cart is not ACTIVE"
                )
            action = self._build_cart_action(
                action_id=f"act_{uuid.uuid4().hex[:12]}",
                action="cart",
                tenant_id=tenant_id,
                principal_id=cart.principal_id,
                agent_id=cart.agent_id,
                cart_id=cart_id,
            )

            agent = None
            if self._agent_repo is not None:
                agent = self._agent_repo.get(tenant_id, cart.agent_id)
            if agent is None:
                raise InvalidIdentityError(
                    f"Agent '{cart.agent_id}' not found in tenant '{tenant_id}'"
                )
            self._auth_service.authorize_action(agent, action, tenant_id)

            variant = (
                self._variant_repo.get(tenant_id, variant_id)
                if self._variant_repo is not None
                else None
            )
            if variant is None:
                raise InvalidCommerceError(
                    f"Variant '{variant_id}' not found in tenant '{tenant_id}'"
                )
            product = (
                self._product_repo.get(tenant_id, variant.product_id)
                if self._product_repo is not None
                else None
            )
            if product is None:
                raise InvalidCommerceError(
                    f"Product '{variant.product_id}' not found in tenant '{tenant_id}'"
                )

            updated = cart.add_item(
                variant_id=variant_id,
                quantity=quantity,
                merchant_id=product.merchant_id,
            )
            self._cart_repo.save(tenant_id, updated)
            self._audit(
                AuditEventType.ACTION_REQUESTED,
                action,
                tenant_id,
                actor=cart.agent_id,
                data={
                    "action": "cart_add_item",
                    "cart_id": cart_id,
                    "variant_id": variant_id,
                    "quantity": quantity,
                },
                trace_id=trace_id,
            )
            return updated

    def remove_cart_item(
        self,
        tenant_id: str,
        cart_id: str,
        variant_id: str,
        trace_id: str | None = None,
    ) -> Cart:
        """Remove a line item from an ACTIVE cart (ADR-0006)."""
        if self._cart_repo is None:
            raise InvalidCommerceError("Cart repository not configured")

        with self._cart_checkout_lock(tenant_id, cart_id):
            cart = self._load_cart_or_fail(tenant_id, cart_id)
            if cart.status is not CartStatus.ACTIVE:
                raise InvalidCommerceError(
                    f"Cannot modify cart '{cart_id}' in status '{cart.status.value}'; cart is not ACTIVE"
                )
            action = self._build_cart_action(
                action_id=f"act_{uuid.uuid4().hex[:12]}",
                action="cart",
                tenant_id=tenant_id,
                principal_id=cart.principal_id,
                agent_id=cart.agent_id,
                cart_id=cart_id,
            )

            agent = None
            if self._agent_repo is not None:
                agent = self._agent_repo.get(tenant_id, cart.agent_id)
            if agent is None:
                raise InvalidIdentityError(
                    f"Agent '{cart.agent_id}' not found in tenant '{tenant_id}'"
                )
            self._auth_service.authorize_action(agent, action, tenant_id)

            updated = cart.remove_item(variant_id)
            self._cart_repo.save(tenant_id, updated)
            self._audit(
                AuditEventType.ACTION_REQUESTED,
                action,
                tenant_id,
                actor=cart.agent_id,
                data={"action": "cart_remove_item", "cart_id": cart_id, "variant_id": variant_id},
                trace_id=trace_id,
            )
            return updated

    def get_cart_payload(self, tenant_id: str, cart_id: str) -> dict[str, Any] | None:
        """Return a read-only view of a cart with live prices and availability (ADR-0006)."""
        if self._cart_repo is None:
            return None
        cart = self._cart_repo.get(tenant_id, cart_id)
        if cart is None:
            return None

        items_payload: list[dict[str, Any]] = []
        line_amounts: list[Money] = []
        all_resolvable = True
        for item in cart.items:
            variant = (
                self._variant_repo.get(tenant_id, item.variant_id)
                if self._variant_repo is not None
                else None
            )
            product = (
                self._product_repo.get(tenant_id, variant.product_id)
                if variant is not None and self._product_repo is not None
                else None
            )
            inventory = (
                self._inventory_repo.get(tenant_id, item.variant_id)
                if self._inventory_repo is not None
                else None
            )
            line_total = variant.price.multiply(item.quantity) if variant is not None else None
            if line_total is not None:
                line_amounts.append(line_total)
            else:
                all_resolvable = False
            items_payload.append(
                {
                    "variant_id": item.variant_id,
                    "quantity": item.quantity,
                    "product_id": product.product_id if product is not None else None,
                    "name": variant.name if variant is not None else None,
                    "sku": variant.sku if variant is not None else None,
                    "unit_price_minor": variant.price.minor_units if variant is not None else None,
                    "currency": variant.price.currency if variant is not None else None,
                    "available": inventory.effective_available if inventory is not None else 0,
                    "line_total_minor": line_total.minor_units if line_total is not None else None,
                    "resolved": variant is not None and product is not None,
                }
            )

        total_minor: int | None = None
        total_currency: str | None = None
        if all_resolvable and line_amounts:
            try:
                total = total_money(tuple(line_amounts), currency=line_amounts[0].currency)
                total_minor = total.minor_units
                total_currency = total.currency
            except CurrencyMismatchError:
                total_minor = None
                total_currency = None

        return {
            "cart_id": cart.cart_id,
            "tenant_id": cart.tenant_id,
            "principal_id": cart.principal_id,
            "agent_id": cart.agent_id,
            "merchant_id": cart.merchant_id,
            "status": cart.status.value,
            "items": items_payload,
            "total_minor": total_minor,
            "currency": total_currency,
            "created_at": cart.created_at.isoformat(),
            "updated_at": cart.updated_at.isoformat(),
        }

    def _resolve_cart_lines(
        self, tenant_id: str, cart: Cart
    ) -> tuple[list[tuple[CartItem, ProductVariant, Product, Inventory | None]], str | None]:
        """Resolve every cart item to its live variant, product, and inventory (ADR-0006).

        Returns (lines, rejection_reason); rejection_reason is set when any line cannot
        be resolved and checkout must fail closed.
        """
        lines: list[tuple[CartItem, ProductVariant, Product, Inventory | None]] = []
        for item in cart.items:
            variant = (
                self._variant_repo.get(tenant_id, item.variant_id)
                if self._variant_repo is not None
                else None
            )
            if variant is None:
                return [], f"Variant '{item.variant_id}' not found"
            product = (
                self._product_repo.get(tenant_id, variant.product_id)
                if self._product_repo is not None
                else None
            )
            if product is None:
                return [], f"Product '{variant.product_id}' not found"
            inventory = (
                self._inventory_repo.get(tenant_id, item.variant_id)
                if self._inventory_repo is not None
                else None
            )
            lines.append((item, variant, product, inventory))
        return lines, None

    def _cart_total_or_none(
        self, lines: list[tuple[CartItem, ProductVariant, Product, Inventory | None]]
    ) -> tuple[Money | None, str | None]:
        """Compute the deterministic cart total, or a rejection reason if currencies differ."""
        line_amounts = [
            variant.price.multiply(item.quantity) for item, variant, _product, _inv in lines
        ]
        if not line_amounts:
            return None, "Cart is empty"
        try:
            total = total_money(tuple(line_amounts), currency=line_amounts[0].currency)
        except CurrencyMismatchError as err:
            return None, f"Cart contains mixed currencies: {err}"
        return total, None

    def _cart_idempotency_check(
        self,
        action: ActionRequest,
        tenant_id: str,
        idempotency_key: str | None,
        cart_id: str,
        *,
        approval_id: str | None = None,
        allow_approval_transition: bool = False,
    ) -> CartCheckoutResult | None:
        """Return a cached checkout, or allow exact pending-approval execution to resume."""
        if self._idempotency_store is None or idempotency_key is None:
            return None
        existing = self._idempotency_store.get(tenant_id, idempotency_key)
        if existing is None:
            return None

        continue_approved_execution = self._validate_cached_idempotency_request(
            existing,
            action,
            idempotency_key,
            "cart_checkout",
            self._idempotency_fingerprint(
                action, "cart_checkout", cart_id=cart_id, approval_id=approval_id
            ),
            approval_id=approval_id,
            allow_approval_transition=allow_approval_transition,
            pending_request_fingerprint=(
                self._idempotency_fingerprint(action, "cart_checkout", cart_id=cart_id)
                if allow_approval_transition
                else None
            ),
            fingerprint_with_stored_amount=(
                self._fingerprint_with_cached_amount(
                    existing, action, "cart_checkout", cart_id=cart_id
                )
                if allow_approval_transition
                else None
            ),
            legacy_request_matches=self._legacy_cart_request_matches(
                existing, action, cart_id, approval_id
            ),
        )
        if continue_approved_execution:
            return None

        cached_cart = None
        stored_cart_id = existing.result_data.get("cart_id")
        if stored_cart_id and self._cart_repo is not None:
            cached_cart = self._cart_repo.get(tenant_id, str(stored_cart_id))
        cached_orders: list[Order] = []
        raw_order_ids = existing.result_data.get("order_ids")
        if isinstance(raw_order_ids, list) and self._order_repo is not None:
            for raw_order_id in raw_order_ids:
                order = self._order_repo.get(tenant_id, str(raw_order_id))
                if order is not None:
                    cached_orders.append(order)
        cached_payment = None
        payment_id = existing.result_data.get("payment_id")
        if payment_id and self._payment_repo is not None:
            cached_payment = self._payment_repo.get(tenant_id, str(payment_id))
        status_raw = existing.result_data.get("status", "COMPLETED")
        try:
            cached_status = ActionStatus(status_raw)
        except ValueError:
            cached_status = ActionStatus.COMPLETED
        decision_raw = existing.result_data.get("decision", "ALLOW")
        try:
            cached_decision = PolicyDecision(decision_raw)
        except ValueError:
            cached_decision = PolicyDecision.ALLOW
        cached_approval = None
        cached_approval_id = existing.result_data.get("approval_id")
        if cached_approval_id is not None and self._approval_repo is not None:
            cached_approval = self._approval_repo.get(tenant_id, str(cached_approval_id))
        if cached_status is ActionStatus.AWAITING_APPROVAL and cached_approval is None:
            raise self._idempotency_conflict(idempotency_key, "pending approval record is missing")
        return CartCheckoutResult(
            action_id=action.action_id,
            tenant_id=tenant_id,
            status=self._settled_replay_status(cached_status, cached_payment, cached_orders),
            decision=cached_decision,
            cart=cached_cart,
            orders=tuple(cached_orders),
            payment=cached_payment,
            approval=cached_approval,
        )

    def execute_cart_purchase(
        self,
        action: ActionRequest,
        tenant_id: str,
        cart_id: str,
        idempotency_key: str | None = None,
        trace_id: str | None = None,
    ) -> CartCheckoutResult:
        """Execute the canonical multi-item cart checkout flow (ADR-0006).

        Serialized per (tenant, cart): two concurrent checkouts of the same ACTIVE
        cart can never both reach the payment pipeline; the loser observes
        CHECKED_OUT and fails closed (§43, §177 duplicate-payment defense).
        """
        key = idempotency_key or f"idem_{action.action_id}"
        rejection = self._prevalidate_uncached_action(
            action, tenant_id, key, trace_id, cart_id=cart_id
        )
        if rejection is not None:
            return CartCheckoutResult(
                action_id=action.action_id,
                tenant_id=tenant_id,
                status=ActionStatus.FAILED,
                decision=PolicyDecision.DENY,
                rejection_reason=rejection,
            )
        with (
            self._execution_scope(
                action,
                tenant_id,
                key,
                "cart_checkout",
                self._idempotency_fingerprint(action, "cart_checkout", cart_id=cart_id),
                cart_id=cart_id,
            ) as claim,
            self._cart_checkout_lock(tenant_id, cart_id),
        ):
            result = self._execute_cart_purchase_locked(
                action=action,
                tenant_id=tenant_id,
                cart_id=cart_id,
                idempotency_key=key,
                trace_id=trace_id,
                execution_claim=claim,
            )
            self._complete_execution(claim, result, action)
            return result

    def _execute_cart_purchase_locked(
        self,
        action: ActionRequest,
        tenant_id: str,
        cart_id: str,
        idempotency_key: str | None = None,
        trace_id: str | None = None,
        *,
        execution_claim: ExecutionClaim | None = None,
    ) -> CartCheckoutResult:
        """Cart checkout body; caller must hold the cart checkout lock (ADR-0006)."""
        if action.tenant_id != tenant_id:
            raise CrossTenantAccessError("ActionRequest tenant does not match context")

        idempotency_key = idempotency_key or f"idem_{action.action_id}"

        replay = self._cart_idempotency_check(action, tenant_id, idempotency_key, cart_id)
        if replay is not None:
            return replay

        self._audit(
            AuditEventType.ACTION_REQUESTED,
            action,
            tenant_id,
            actor=action.agent_id,
            data={"action": action.action, "cart_id": cart_id, "amount": str(action.amount)},
            trace_id=trace_id,
        )

        agent = None
        if self._agent_repo is not None:
            agent = self._agent_repo.get(tenant_id, action.agent_id)
        if agent is None:
            self._audit(
                AuditEventType.POLICY_EVALUATED,
                action,
                tenant_id,
                actor="auth_service",
                data={
                    "decision": "DENIED",
                    "reason": "UNREGISTERED_AGENT",
                    "agent_id": action.agent_id,
                },
                trace_id=trace_id,
            )
            return CartCheckoutResult(
                action_id=action.action_id,
                tenant_id=tenant_id,
                status=ActionStatus.FAILED,
                decision=PolicyDecision.DENY,
                rejection_reason=f"Agent '{action.agent_id}' not found in tenant '{tenant_id}'",
            )

        try:
            self._auth_service.authorize_action(agent, action, tenant_id)
        except DomainError as err:
            self._audit(
                AuditEventType.POLICY_EVALUATED,
                action,
                tenant_id,
                actor="auth_service",
                data={"decision": "DENIED", "error": str(err)},
                trace_id=trace_id,
            )
            return CartCheckoutResult(
                action_id=action.action_id,
                tenant_id=tenant_id,
                status=ActionStatus.FAILED,
                decision=PolicyDecision.DENY,
                rejection_reason=f"Authorization rejected: {err}",
            )

        cart = self._cart_repo.get(tenant_id, cart_id) if self._cart_repo is not None else None
        if cart is None:
            return CartCheckoutResult(
                action_id=action.action_id,
                tenant_id=tenant_id,
                status=ActionStatus.FAILED,
                decision=PolicyDecision.DENY,
                rejection_reason=f"Cart '{cart_id}' not found",
            )
        if cart.status is not CartStatus.ACTIVE:
            return CartCheckoutResult(
                action_id=action.action_id,
                tenant_id=tenant_id,
                status=ActionStatus.FAILED,
                decision=PolicyDecision.DENY,
                cart=cart,
                rejection_reason=f"Cart '{cart_id}' is not ACTIVE (status: {cart.status.value})",
            )
        claim_id = (
            execution_claim.owner_token
            if execution_claim is not None
            else f"claim_{uuid.uuid4().hex}"
        )
        claimed = (
            self._cart_repo.claim_for_checkout(
                tenant_id,
                cart_id,
                claim_id,
                now=execution_claim.claimed_at
                if execution_claim is not None
                else datetime.now(UTC),
                execution_key=execution_claim.key
                if execution_claim is not None and execution_claim.store is not None
                else None,
                execution_store=execution_claim.store if execution_claim is not None else None,
            )
            if self._cart_repo is not None
            else True
        )
        if not claimed:
            return CartCheckoutResult(
                action_id=action.action_id,
                tenant_id=tenant_id,
                status=ActionStatus.FAILED,
                decision=PolicyDecision.DENY,
                cart=cart,
                rejection_reason=f"Cart '{cart_id}' checkout is already in progress",
            )

        cart = self._claimed_execution_cart(tenant_id, cart_id, claim_id, execution_claim)
        if not cart.items:
            if self._cart_repo is not None:
                self._cart_repo.mark_active(tenant_id, cart_id, expected_claim_id=claim_id)
            return CartCheckoutResult(
                action_id=action.action_id,
                tenant_id=tenant_id,
                status=ActionStatus.FAILED,
                decision=PolicyDecision.DENY,
                cart=cart,
                rejection_reason="Cart is empty",
            )

        lines, rejection = self._resolve_cart_lines(tenant_id, cart)
        if rejection is not None:
            if self._cart_repo is not None:
                self._cart_repo.mark_active(tenant_id, cart_id, expected_claim_id=claim_id)
            self._audit(
                AuditEventType.POLICY_EVALUATED,
                action,
                tenant_id,
                actor="commerce_service",
                data={"decision": "DENIED", "reason": rejection},
                trace_id=trace_id,
            )
            return CartCheckoutResult(
                action_id=action.action_id,
                tenant_id=tenant_id,
                status=ActionStatus.FAILED,
                decision=PolicyDecision.DENY,
                cart=cart,
                rejection_reason=rejection,
            )

        merchant_id = cart.merchant_id or lines[0][2].merchant_id
        if any(line_product.merchant_id != merchant_id for _i, _v, line_product, _inv in lines):
            if self._cart_repo is not None:
                self._cart_repo.mark_active(tenant_id, cart_id, expected_claim_id=claim_id)
            return CartCheckoutResult(
                action_id=action.action_id,
                tenant_id=tenant_id,
                status=ActionStatus.FAILED,
                decision=PolicyDecision.DENY,
                cart=cart,
                rejection_reason="Cart contains items from multiple merchants",
            )

        if self._permissions_repo is not None:
            perms = self._permissions_repo.get(tenant_id, agent.agent_id)
            if perms is not None:
                for _item, _variant, line_product, _inv in lines:
                    if not perms.allows_category(line_product.category):
                        if self._cart_repo is not None:
                            self._cart_repo.mark_active(
                                tenant_id, cart_id, expected_claim_id=claim_id
                            )
                        self._audit(
                            AuditEventType.POLICY_EVALUATED,
                            action,
                            tenant_id,
                            actor="auth_service",
                            data={"decision": "DENIED", "category": line_product.category},
                            trace_id=trace_id,
                        )
                        return CartCheckoutResult(
                            action_id=action.action_id,
                            tenant_id=tenant_id,
                            status=ActionStatus.FAILED,
                            decision=PolicyDecision.DENY,
                            cart=cart,
                            rejection_reason=(
                                f"Category '{line_product.category}' is not permitted for "
                                f"agent '{agent.agent_id}'"
                            ),
                        )

        total, total_rejection = self._cart_total_or_none(lines)
        if total_rejection is not None or total is None:
            if self._cart_repo is not None:
                self._cart_repo.mark_active(tenant_id, cart_id, expected_claim_id=claim_id)
            return CartCheckoutResult(
                action_id=action.action_id,
                tenant_id=tenant_id,
                status=ActionStatus.FAILED,
                decision=PolicyDecision.DENY,
                cart=cart,
                rejection_reason=total_rejection or "Cart total could not be computed",
            )

        merchant_verification = self._verify_cart_merchant(
            tenant_id, action, merchant_id, total, trace_id
        )
        if merchant_verification is not None:
            if self._cart_repo is not None:
                self._cart_repo.mark_active(tenant_id, cart_id, expected_claim_id=claim_id)
            merchant_verification = replace(merchant_verification, cart=cart)
            return merchant_verification

        for _item, variant, line_product, inventory in lines:
            self._record_catalog_evidence(
                tenant_id=tenant_id,
                variant=variant,
                product=line_product,
                inventory=inventory,
                merchant_id=merchant_id,
            )

        conflicts = self._detect_cart_conflicts(tenant_id, action, cart, lines, total)
        if conflicts:
            if self._cart_repo is not None:
                self._cart_repo.mark_active(tenant_id, cart_id, expected_claim_id=claim_id)
            self._audit(
                AuditEventType.CONFLICT_DETECTED,
                action,
                tenant_id,
                actor="conflict_detector",
                data={
                    "conflict_count": len(conflicts),
                    "first_conflict": conflicts[0].conflict_type.value,
                },
                trace_id=trace_id,
            )
            return CartCheckoutResult(
                action_id=action.action_id,
                tenant_id=tenant_id,
                status=ActionStatus.FAILED,
                decision=PolicyDecision.DENY,
                cart=cart,
                conflicts=conflicts,
                rejection_reason="Evidence conflict detected (price/inventory mismatch)",
            )

        decision_summary = self._evaluate_cart_decision(action, tenant_id, total, trace_id)

        if action.amount is None:
            if self._cart_repo is not None:
                self._cart_repo.mark_active(tenant_id, cart_id, expected_claim_id=claim_id)
            return CartCheckoutResult(
                action_id=action.action_id,
                tenant_id=tenant_id,
                status=ActionStatus.FAILED,
                decision=PolicyDecision.DENY,
                cart=cart,
                rejection_reason="Action has no amount specified",
            )

        limits = SpendingLimits(
            per_transaction_minor=200000,
            daily_minor=500000,
            requires_approval_above_minor=200000,
        )
        if self._permissions_repo is not None and agent is not None:
            perms = self._permissions_repo.get(tenant_id, agent.agent_id)
            if perms is not None:
                limits = perms.limits

        policy_only_result, combined_result = self._check_and_allocate_daily_spend(
            tenant_id=tenant_id,
            agent_id=action.agent_id,
            amount=action.amount,
            limits=limits,
            advisory=decision_summary,
            allocation_id=action.action_id,
            execution_claim=execution_claim,
        )
        self._audit_policy_or_release(
            action,
            tenant_id,
            combined_result,
            data={
                "decision": combined_result.decision.value,
                "policy_only_decision": policy_only_result.decision.value,
                "combined_decision": combined_result.decision.value,
                "requires_approval": combined_result.requires_approval,
                "cart_id": cart_id,
            },
            trace_id=trace_id,
        )

        if combined_result.decision is PolicyDecision.DENY:
            if self._cart_repo is not None:
                self._cart_repo.mark_active(tenant_id, cart_id, expected_claim_id=claim_id)
            reason_msg = (
                combined_result.reasons[0].message
                if combined_result.reasons
                else "Policy limit exceeded"
            )
            return CartCheckoutResult(
                action_id=action.action_id,
                tenant_id=tenant_id,
                status=ActionStatus.FAILED,
                decision=PolicyDecision.DENY,
                cart=cart,
                decision_summary=decision_summary,
                rejection_reason=reason_msg,
            )

        if combined_result.decision is PolicyDecision.REVIEW:
            if execution_claim is not None:
                execution_claim.effects()
            if self._cart_repo is not None:
                self._cart_repo.mark_active(tenant_id, cart_id, expected_claim_id=claim_id)
            reason_msg = (
                combined_result.reasons[-1].message
                if combined_result.reasons
                else "Cart total exceeds autonomous threshold; awaiting human review"
            )
            approval = self._approval_service.create_approval(
                action=action,
                tenant_id=tenant_id,
                reason=reason_msg,
                merchant_id=merchant_id,
            )
            if self._idempotency_store is not None:
                self._save_execution_result(
                    tenant_id,
                    execution_claim,
                    IdempotencyRecord(
                        key=idempotency_key,
                        tenant_id=tenant_id,
                        operation_type="cart_checkout",
                        request_hash=action.action_id,
                        result_data={
                            "cart_id": cart_id,
                            "approval_id": approval.approval_id,
                            "status": ActionStatus.AWAITING_APPROVAL.value,
                            "decision": PolicyDecision.REVIEW.value,
                            "amount_minor": action.amount.minor_units,
                            "currency": action.amount.currency,
                            "action_id": action.action_id,
                            "request_fingerprint": self._idempotency_fingerprint(
                                action, "cart_checkout", cart_id=cart_id
                            ),
                        },
                    ),
                )
            self._audit(
                AuditEventType.APPROVAL_REQUESTED,
                action,
                tenant_id,
                actor="system",
                data={
                    "approval_id": approval.approval_id,
                    "cart_id": cart_id,
                    "amount": str(action.amount),
                },
                trace_id=trace_id,
            )
            return CartCheckoutResult(
                action_id=action.action_id,
                tenant_id=tenant_id,
                status=ActionStatus.AWAITING_APPROVAL,
                decision=PolicyDecision.REVIEW,
                cart=cart,
                approval=approval,
                decision_summary=decision_summary,
            )

        try:
            return self._execute_cart_order_and_payment_pipeline(
                action=action,
                tenant_id=tenant_id,
                cart=cart,
                lines=lines,
                merchant_id=merchant_id,
                decision_summary=decision_summary,
                idempotency_key=idempotency_key or f"idem_{action.action_id}",
                trace_id=trace_id,
                execution_claim=execution_claim,
            )
        except Exception:
            if execution_claim is not None:
                raise
            if action.amount is not None:
                self._release_daily_spend(
                    tenant_id,
                    action.agent_id,
                    action.amount.minor_units,
                    allocation_id=action.action_id,
                )
            if self._cart_repo is not None:
                self._cart_repo.mark_active(tenant_id, cart_id, expected_claim_id=claim_id)
            raise

    def _verify_cart_merchant(
        self,
        tenant_id: str,
        action: ActionRequest,
        merchant_id: str,
        total: Money,
        trace_id: str | None,
    ) -> CartCheckoutResult | None:
        """Verify merchant lifecycle and limits for the cart total (§37, §177 Vector 9)."""
        if self._merchant_repo is None:
            return None
        merchant = self._merchant_repo.get(tenant_id, merchant_id)
        if merchant is None:
            return CartCheckoutResult(
                action_id=action.action_id,
                tenant_id=tenant_id,
                status=ActionStatus.FAILED,
                decision=PolicyDecision.DENY,
                rejection_reason=f"Merchant '{merchant_id}' not found in tenant '{tenant_id}'",
            )
        if not merchant.is_active or merchant.status != MerchantStatus.ACTIVE:
            return CartCheckoutResult(
                action_id=action.action_id,
                tenant_id=tenant_id,
                status=ActionStatus.FAILED,
                decision=PolicyDecision.DENY,
                rejection_reason=f"Merchant '{merchant_id}' is {merchant.status.value} (not active)",
            )
        if not merchant.allowed_agent_purchase:
            return CartCheckoutResult(
                action_id=action.action_id,
                tenant_id=tenant_id,
                status=ActionStatus.FAILED,
                decision=PolicyDecision.DENY,
                rejection_reason=(
                    f"Merchant '{merchant_id}' does not allow autonomous agent purchases"
                ),
            )
        if (
            merchant.max_order_amount_minor is not None
            and total.minor_units > merchant.max_order_amount_minor
        ):
            return CartCheckoutResult(
                action_id=action.action_id,
                tenant_id=tenant_id,
                status=ActionStatus.FAILED,
                decision=PolicyDecision.DENY,
                rejection_reason=(
                    f"Cart total exceeds merchant max order limit of "
                    f"{merchant.max_order_amount_minor} minor units"
                ),
            )
        return None

    def _detect_cart_conflicts(
        self,
        tenant_id: str,
        action: ActionRequest,
        cart: Cart,
        lines: list[tuple[CartItem, ProductVariant, Product, Inventory | None]],
        total: Money,
    ) -> tuple[EvidenceConflict, ...]:
        """Detect price and inventory conflicts for a cart checkout (§33)."""
        conflicts: list[EvidenceConflict] = list(
            EvidenceConflictDetector.detect_all_conflicts(
                tenant_id=tenant_id,
                resource_id=cart.cart_id,
                asserted_price=action.amount,
                merchant_price=total,
            )
        )
        for item, _variant, _product, inventory in lines:
            inventory_conflict = EvidenceConflictDetector.detect_inventory_conflict(
                asserted_available=None,
                actual_available=inventory.effective_available if inventory is not None else 0,
                requested_qty=item.quantity,
                tenant_id=tenant_id,
                resource_id=item.variant_id,
            )
            if inventory_conflict is not None:
                conflicts.append(inventory_conflict)
        return tuple(conflicts)

    def _evaluate_cart_decision(
        self,
        action: ActionRequest,
        tenant_id: str,
        total: Money,
        trace_id: str | None,
    ) -> Decision | None:
        """Run the advisory decision engine on the cart total (§28, §177 Vector 5, ADR-0015)."""
        if self._decision_engine is None:
            return None
        t0 = time.perf_counter()
        try:
            context = DecisionContext(
                action_id=action.action_id,
                tenant_id=tenant_id,
                agent_id=action.agent_id,
                amount=total,
                category="cart",
                user_prompt=action.intent.purpose,
                protocol_text=action.intent.purpose,
            )
            decision_summary = self._decision_engine.evaluate(context)
        except Exception:
            logger.exception(
                "Advisory decision engine failed; failing closed to fallback review",
                extra={"action_id": action.action_id, "tenant_id": tenant_id},
            )
            decision_summary = Decision(
                decision_id=f"dec_fb_{uuid.uuid4().hex[:16]}",
                recommendation=DecisionRecommendation.REVIEW,
                risk_level=RiskLevel.HIGH,
                confidence=0.0,
                fallback=True,
                factors=(
                    DecisionFactor(
                        code="DECISION_ENGINE_EXCEPTION",
                        description="Advisory decision engine raised an exception",
                        weight=1.0,
                    ),
                ),
                model_provider="decision_engine_fallback",
                model_version="fallback-v1",
            )
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        self._audit(
            AuditEventType.JEV_EVALUATED,
            action,
            tenant_id,
            actor=decision_summary.model_provider,
            data={
                "recommendation": decision_summary.recommendation.value,
                "risk_level": decision_summary.risk_level.value,
                "confidence": decision_summary.confidence,
                "model_version": decision_summary.model_version,
                "prompt_version": decision_summary.prompt_version,
                "tool_policy_version": decision_summary.tool_policy_version,
                "policy_version": decision_summary.policy_version,
                "latency_ms": latency_ms,
                "fallback": decision_summary.fallback,
                "factor_codes": [f.code for f in decision_summary.factors],
                "factors": [{"code": f.code, "weight": f.weight} for f in decision_summary.factors],
            },
            trace_id=trace_id,
        )
        return decision_summary

    def execute_approved_cart_purchase(
        self,
        approval_id: str,
        action: ActionRequest,
        tenant_id: str,
        idempotency_key: str | None = None,
        trace_id: str | None = None,
    ) -> CartCheckoutResult:
        """Execute a cart checkout previously approved by a human (§20, ADR-0006).

        Shares the per-(tenant, cart) checkout lock with execute_cart_purchase so an
        approved execution and an autonomous attempt on the same cart cannot race
        into duplicate payments (§43, §177).
        """
        key = idempotency_key or f"idem_{action.action_id}"
        self._prevalidate_uncached_approval(approval_id, action, tenant_id, key)
        with (
            self._execution_scope(
                action,
                tenant_id,
                key,
                "cart_checkout",
                self._idempotency_fingerprint(
                    action, "cart_checkout", cart_id=action.resource.id, approval_id=approval_id
                ),
                cart_id=action.resource.id,
                approval_id=approval_id,
            ) as claim,
            self._cart_checkout_lock(tenant_id, action.resource.id),
        ):
            result = self._execute_approved_cart_purchase_locked(
                approval_id=approval_id,
                action=action,
                tenant_id=tenant_id,
                idempotency_key=key,
                trace_id=trace_id,
                execution_claim=claim,
            )
            self._complete_execution(claim, result, action, approval_id)
            return result

    def _execute_approved_cart_purchase_locked(
        self,
        approval_id: str,
        action: ActionRequest,
        tenant_id: str,
        idempotency_key: str | None = None,
        trace_id: str | None = None,
        *,
        execution_claim: ExecutionClaim | None = None,
    ) -> CartCheckoutResult:
        """Approved checkout body; caller must hold the cart checkout lock (ADR-0006)."""
        if self._approval_repo is None:
            raise InvalidCommerceError("Approval repository not configured")

        idempotency_key = idempotency_key or f"idem_{action.action_id}"

        replay = self._cart_idempotency_check(
            action,
            tenant_id,
            idempotency_key,
            action.resource.id,
            approval_id=approval_id,
            allow_approval_transition=True,
        )
        if replay is not None:
            return replay

        cart_id = action.resource.id
        cart = self._cart_repo.get(tenant_id, cart_id) if self._cart_repo is not None else None
        resolved_merchant_id = cart.merchant_id if cart is not None else None

        # Fetch and verify WITHOUT consuming (§20). Cart, lifecycle, price,
        # and merchant revalidation below run BEFORE the atomic consume so
        # transient failures do not burn the single-use human approval.
        pre_appr = self._approval_repo.get(tenant_id, approval_id)
        if pre_appr is None:
            raise InvalidCommerceError(
                f"Approval '{approval_id}' not found in tenant '{tenant_id}'"
            )
        if pre_appr.status == ApprovalStatus.CONSUMED:
            raise ApprovalAlreadyConsumedError(
                f"Approval '{approval_id}' has already been consumed"
            )
        if not pre_appr.is_approved:
            raise ApprovalBindingMismatchError(
                f"Approval is in status '{pre_appr.status.value}', not APPROVED"
            )
        self._approval_service.verify_binding(pre_appr, action, merchant_id=resolved_merchant_id)
        consumed_approval = pre_appr

        agent = None
        if self._agent_repo is not None:
            agent = self._agent_repo.get(tenant_id, action.agent_id)
        if agent is None:
            return CartCheckoutResult(
                action_id=action.action_id,
                tenant_id=tenant_id,
                status=ActionStatus.FAILED,
                decision=PolicyDecision.DENY,
                rejection_reason=f"Agent '{action.agent_id}' not found in tenant '{tenant_id}'",
            )
        try:
            self._auth_service.authorize_action(agent, action, tenant_id)
        except DomainError as err:
            return CartCheckoutResult(
                action_id=action.action_id,
                tenant_id=tenant_id,
                status=ActionStatus.FAILED,
                decision=PolicyDecision.DENY,
                rejection_reason=f"Authorization rejected: {err}",
            )

        if cart is None:
            return CartCheckoutResult(
                action_id=action.action_id,
                tenant_id=tenant_id,
                status=ActionStatus.FAILED,
                decision=PolicyDecision.DENY,
                rejection_reason=f"Cart '{cart_id}' not found",
            )
        if cart.status is not CartStatus.ACTIVE:
            return CartCheckoutResult(
                action_id=action.action_id,
                tenant_id=tenant_id,
                status=ActionStatus.FAILED,
                decision=PolicyDecision.DENY,
                cart=cart,
                rejection_reason=f"Cart '{cart_id}' is not ACTIVE (status: {cart.status.value})",
            )
        claim_id = (
            execution_claim.owner_token
            if execution_claim is not None
            else f"claim_{uuid.uuid4().hex}"
        )
        claimed = (
            self._cart_repo.claim_for_checkout(
                tenant_id,
                cart_id,
                claim_id,
                now=execution_claim.claimed_at
                if execution_claim is not None
                else datetime.now(UTC),
                execution_key=execution_claim.key
                if execution_claim is not None and execution_claim.store is not None
                else None,
                execution_store=execution_claim.store if execution_claim is not None else None,
            )
            if self._cart_repo is not None
            else True
        )
        if not claimed:
            return CartCheckoutResult(
                action_id=action.action_id,
                tenant_id=tenant_id,
                status=ActionStatus.FAILED,
                decision=PolicyDecision.DENY,
                cart=cart,
                rejection_reason=f"Cart '{cart_id}' checkout is already in progress",
            )
        cart = self._claimed_execution_cart(tenant_id, cart_id, claim_id, execution_claim)
        if not cart.items:
            if self._cart_repo is not None:
                self._cart_repo.mark_active(tenant_id, cart_id, expected_claim_id=claim_id)
            return CartCheckoutResult(
                action_id=action.action_id,
                tenant_id=tenant_id,
                status=ActionStatus.FAILED,
                decision=PolicyDecision.DENY,
                cart=cart,
                rejection_reason="Cart is empty",
            )

        lines, rejection = self._resolve_cart_lines(tenant_id, cart)
        if rejection is not None:
            if self._cart_repo is not None:
                self._cart_repo.mark_active(tenant_id, cart_id, expected_claim_id=claim_id)
            return CartCheckoutResult(
                action_id=action.action_id,
                tenant_id=tenant_id,
                status=ActionStatus.FAILED,
                decision=PolicyDecision.DENY,
                cart=cart,
                rejection_reason=rejection,
            )

        merchant_id = cart.merchant_id or lines[0][2].merchant_id
        total, total_rejection = self._cart_total_or_none(lines)
        if total_rejection is not None or total is None:
            if self._cart_repo is not None:
                self._cart_repo.mark_active(tenant_id, cart_id, expected_claim_id=claim_id)
            return CartCheckoutResult(
                action_id=action.action_id,
                tenant_id=tenant_id,
                status=ActionStatus.FAILED,
                decision=PolicyDecision.DENY,
                cart=cart,
                rejection_reason=total_rejection or "Cart total could not be computed",
            )

        conflicts = self._detect_cart_conflicts(tenant_id, action, cart, lines, total)
        if conflicts:
            if self._cart_repo is not None:
                self._cart_repo.mark_active(tenant_id, cart_id, expected_claim_id=claim_id)
            return CartCheckoutResult(
                action_id=action.action_id,
                tenant_id=tenant_id,
                status=ActionStatus.FAILED,
                decision=PolicyDecision.DENY,
                cart=cart,
                conflicts=conflicts,
                rejection_reason="Evidence conflict detected (price/inventory mismatch)",
            )

        merchant_verification = self._verify_cart_merchant(
            tenant_id, action, merchant_id, total, trace_id
        )
        if merchant_verification is not None:
            if self._cart_repo is not None:
                self._cart_repo.mark_active(tenant_id, cart_id, expected_claim_id=claim_id)
            merchant_verification = replace(merchant_verification, cart=cart)
            return merchant_verification

        # Atomic check-and-consume AFTER revalidation (§20, §177 Vector 10).
        # If the execution window elapsed during revalidation, release the cart claim
        # so the failed approval cannot strand the cart in PROCESSING (F-73).
        try:
            with self._approval_lock:
                if execution_claim is not None:
                    execution_claim.effects()
                if hasattr(self._approval_repo, "atomic_consume"):
                    consumed_approval = self._approval_repo.atomic_consume(tenant_id, approval_id)
                else:
                    approval = self._approval_repo.get(tenant_id, approval_id)
                    if approval is None:
                        if self._cart_repo is not None:
                            self._cart_repo.mark_active(
                                tenant_id, cart_id, expected_claim_id=claim_id
                            )
                        raise InvalidCommerceError(
                            f"Approval '{approval_id}' not found in tenant '{tenant_id}'"
                        )
                    if approval.status == ApprovalStatus.CONSUMED:
                        if self._cart_repo is not None:
                            self._cart_repo.mark_active(
                                tenant_id, cart_id, expected_claim_id=claim_id
                            )
                        raise ApprovalAlreadyConsumedError(
                            f"Approval '{approval_id}' has already been consumed"
                        )
                    if not approval.is_approved:
                        if self._cart_repo is not None:
                            self._cart_repo.mark_active(
                                tenant_id, cart_id, expected_claim_id=claim_id
                            )
                        raise ApprovalBindingMismatchError(
                            f"Approval is in status '{approval.status.value}', not APPROVED"
                        )
                    consumed_approval = approval.consume()
                    self._approval_repo.save(tenant_id, consumed_approval)
        except ApprovalExpiredError:
            if self._cart_repo is not None:
                self._cart_repo.mark_active(tenant_id, cart_id, expected_claim_id=claim_id)
            raise

        self._approval_service.verify_binding(
            consumed_approval, action, merchant_id=resolved_merchant_id
        )

        for _item, variant, line_product, inventory in lines:
            self._record_catalog_evidence(
                tenant_id=tenant_id,
                variant=variant,
                product=line_product,
                inventory=inventory,
                merchant_id=merchant_id,
            )

        self._audit(
            AuditEventType.APPROVAL_GRANTED,
            action,
            tenant_id,
            actor=consumed_approval.approver_id or "human_approver",
            data={"approval_id": approval_id, "cart_id": cart_id},
            trace_id=trace_id,
        )

        if action.amount is not None:
            self._allocate_daily_spend(
                tenant_id,
                action.agent_id,
                action.amount.minor_units,
                allocation_id=action.action_id,
            )
        try:
            return self._execute_cart_order_and_payment_pipeline(
                action=action,
                tenant_id=tenant_id,
                cart=cart,
                lines=lines,
                merchant_id=merchant_id,
                approval=consumed_approval,
                idempotency_key=idempotency_key,
                trace_id=trace_id,
                execution_claim=execution_claim,
            )
        except Exception:
            if execution_claim is not None:
                raise
            if action.amount is not None:
                self._release_daily_spend(
                    tenant_id,
                    action.agent_id,
                    action.amount.minor_units,
                    allocation_id=action.action_id,
                )
            if self._cart_repo is not None:
                self._cart_repo.mark_active(tenant_id, cart_id, expected_claim_id=claim_id)
            raise

    def _release_cart_reservations(
        self,
        tenant_id: str,
        lines: list[tuple[CartItem, ProductVariant, Product, Inventory | None]],
        action: ActionRequest,
    ) -> None:
        """Compensate all reserved cart lines, logging (never raising) release failures (§44)."""
        if self._inventory_repo is None:
            return
        for item, _variant, _product, _inv in lines:
            try:
                self._inventory_repo.release(tenant_id, item.variant_id, item.quantity)
            except Exception:
                logger.exception(
                    "Cart inventory compensation failed",
                    extra={
                        "action_id": action.action_id,
                        "tenant_id": tenant_id,
                        "variant_id": item.variant_id,
                    },
                )

    def _rollback_persisted_cart_orders(
        self,
        tenant_id: str,
        orders: list[Order],
        reason: str = "Saga compensation: cart checkout persistence failure",
        action: ActionRequest | None = None,
        trace_id: str | None = None,
    ) -> None:
        """Roll back already-persisted orders to CANCELLED state (§41, §44).

        Secondary exceptions during compensation rollback are logged and suppressed
        to avoid masking the primary checkout/persistence failure.
        """
        if self._order_repo is None or not orders:
            return
        for order in orders:
            try:
                cancelled = order.cancel(reason=reason)
                self._order_repo.save(tenant_id, cancelled)
                if self._audit_ledger is not None:
                    if action is not None:
                        self._audit(
                            AuditEventType.ORDER_CANCELLED,
                            action,
                            tenant_id,
                            actor="order_service",
                            data={
                                "order_id": cancelled.order_id,
                                "reason": reason,
                            },
                            trace_id=trace_id,
                        )
                    else:
                        self._audit_ledger.record_event(
                            event_type=AuditEventType.ORDER_CANCELLED,
                            action_id=None,
                            tenant_id=tenant_id,
                            actor="order_service",
                            data={
                                "order_id": cancelled.order_id,
                                "reason": reason,
                            },
                            agent_id=order.agent_id,
                            trace_id=trace_id,
                        )
            except Exception:
                logger.exception(
                    "Cart order rollback compensation failed",
                    extra={
                        "tenant_id": tenant_id,
                        "order_id": order.order_id,
                    },
                )

    def _execute_cart_order_and_payment_pipeline(
        self,
        action: ActionRequest,
        tenant_id: str,
        cart: Cart,
        lines: list[tuple[CartItem, ProductVariant, Product, Inventory | None]],
        merchant_id: str,
        decision_summary: Decision | None = None,
        approval: Approval | None = None,
        idempotency_key: str | None = None,
        trace_id: str | None = None,
        *,
        execution_claim: ExecutionClaim | None = None,
    ) -> CartCheckoutResult:
        """Reserve-all → pay-once → confirm-all saga with full compensation (ADR-0006)."""
        if action.amount is None:
            if self._cart_repo is not None:
                self._cart_repo.mark_active(
                    tenant_id, cart.cart_id, expected_claim_id=cart.checkout_claim_id
                )
            return CartCheckoutResult(
                action_id=action.action_id,
                tenant_id=tenant_id,
                status=ActionStatus.FAILED,
                decision=PolicyDecision.DENY,
                cart=cart,
                rejection_reason="Amount missing",
            )

        # 1. Reserve every line, compensating already-reserved lines on failure (§44)
        if execution_claim is not None:
            execution_claim.effects()
        reserved_count = 0
        if self._inventory_repo is not None:
            for item, _variant, _product, _inv in lines:
                try:
                    self._inventory_repo.reserve(tenant_id, item.variant_id, item.quantity)
                    reserved_count += 1
                except InsufficientInventoryError as err:
                    self._release_cart_reservations(tenant_id, lines[:reserved_count], action)
                    self._release_daily_spend(
                        tenant_id,
                        action.agent_id,
                        action.amount.minor_units,
                        allocation_id=action.action_id,
                    )
                    if self._cart_repo is not None:
                        self._cart_repo.mark_active(
                            tenant_id, cart.cart_id, expected_claim_id=cart.checkout_claim_id
                        )
                    self._audit(
                        AuditEventType.ORDER_CANCELLED,
                        action,
                        tenant_id,
                        actor="order_service",
                        data={"cart_id": cart.cart_id, "reason": str(err)},
                        trace_id=trace_id,
                    )
                    return CartCheckoutResult(
                        action_id=action.action_id,
                        tenant_id=tenant_id,
                        status=ActionStatus.FAILED,
                        decision=PolicyDecision.DENY,
                        cart=cart,
                        rejection_reason=str(err),
                    )
                except Exception as exc:
                    if execution_claim is not None:
                        current = (
                            execution_claim.store.get_execution(tenant_id, execution_claim.key)
                            if execution_claim.store is not None
                            else None
                        )
                        if execution_claim.store is None or (
                            current is not None
                            and current.owner_token == execution_claim.owner_token
                            and current.phase is ExecutionPhase.EFFECTS_STARTED
                        ):
                            # Only successful calls before this line prove which holds
                            # belong to us. The failing call may have committed, so
                            # retain its cart/spend fence and never retry the checkout.
                            for reserved, _v, _p, _i in lines[:reserved_count]:
                                try:
                                    self._inventory_repo.release_once(
                                        tenant_id,
                                        reserved.variant_id,
                                        reserved.quantity,
                                        operation_id=f"execution:{execution_claim.owner_token}:reservation:{reserved.variant_id}",
                                    )
                                except Exception:
                                    logger.exception("Prior cart reservation compensation failed")
                            self._audit(
                                AuditEventType.ORDER_CANCELLED,
                                action,
                                tenant_id,
                                actor="order_service",
                                data={
                                    "cart_id": cart.cart_id,
                                    "reason": f"Inventory reservation failed: {exc}",
                                },
                                trace_id=trace_id,
                            )
                        raise
                    self._release_cart_reservations(tenant_id, lines[:reserved_count], action)
                    self._release_daily_spend(
                        tenant_id,
                        action.agent_id,
                        action.amount.minor_units,
                        allocation_id=action.action_id,
                    )
                    if self._cart_repo is not None:
                        self._cart_repo.mark_active(
                            tenant_id, cart.cart_id, expected_claim_id=cart.checkout_claim_id
                        )
                    self._audit(
                        AuditEventType.ORDER_CANCELLED,
                        action,
                        tenant_id,
                        actor="order_service",
                        data={
                            "cart_id": cart.cart_id,
                            "reason": f"Inventory reservation failed: {exc}",
                        },
                        trace_id=trace_id,
                    )
                    raise

        # 2. One payment for the whole cart (§39, §41)
        # Fail closed when no provider is wired: cart orders must never be
        # CONFIRMED without a PaymentAttempt (§2.4, §41).
        if self._payment_provider is None:
            self._release_cart_reservations(tenant_id, lines, action)
            self._release_daily_spend(
                tenant_id,
                action.agent_id,
                action.amount.minor_units,
                allocation_id=action.action_id,
            )
            if self._cart_repo is not None:
                self._cart_repo.mark_active(
                    tenant_id, cart.cart_id, expected_claim_id=cart.checkout_claim_id
                )
            self._audit(
                AuditEventType.ORDER_CANCELLED,
                action,
                tenant_id,
                actor="order_service",
                data={"cart_id": cart.cart_id, "reason": "Payment provider not configured"},
                trace_id=trace_id,
            )
            return CartCheckoutResult(
                action_id=action.action_id,
                tenant_id=tenant_id,
                status=ActionStatus.FAILED,
                decision=PolicyDecision.DENY,
                cart=cart,
                rejection_reason="Payment provider not configured",
            )

        payment_attempt = None
        if self._payment_provider is not None:
            idem_key = idempotency_key or f"idem_{action.action_id}"
            try:
                if execution_claim is not None:
                    execution_claim.dispatch()
                payment_attempt = self._payment_provider.create_payment(
                    tenant_id=tenant_id,
                    intent_id=f"intent_{action.action_id}",
                    amount=action.amount,
                    idempotency_key=idem_key,
                )
            except Exception as exc:
                if execution_claim is not None:
                    raise
                self._release_cart_reservations(tenant_id, lines, action)
                self._release_daily_spend(
                    tenant_id,
                    action.agent_id,
                    action.amount.minor_units,
                    allocation_id=action.action_id,
                )
                if self._cart_repo is not None:
                    self._cart_repo.mark_active(
                        tenant_id, cart.cart_id, expected_claim_id=cart.checkout_claim_id
                    )
                self._audit(
                    AuditEventType.ORDER_CANCELLED,
                    action,
                    tenant_id,
                    actor="order_service",
                    data={"cart_id": cart.cart_id, "reason": f"Payment creation failed: {exc}"},
                    trace_id=trace_id,
                )
                raise

            expected_intent_id = f"intent_{action.action_id}"
            if payment_attempt.intent_id != expected_intent_id:
                if execution_claim is not None:
                    raise IdempotencyConflictError(
                        "Payment idempotency key is already bound to another action intent"
                    )
                self._release_cart_reservations(tenant_id, lines, action)
                raise IdempotencyConflictError(
                    "Payment idempotency key is already bound to another action intent"
                )

            if execution_claim is not None:
                execution_claim.bind_payment(payment_attempt.attempt_id)
            self._daily_spend_ledger.bind_payment(
                tenant_id, action.action_id, payment_attempt.attempt_id, cart.cart_id
            )
            if self._payment_repo is not None:
                self._payment_repo.save(tenant_id, payment_attempt)

            if self._provider_mapping_repo is not None:
                prov_payment_id = payment_attempt.provider_payment_id or payment_attempt.attempt_id
                mapping = ProviderTransactionMapping(
                    mapping_id=f"map_{uuid.uuid4().hex[:16]}",
                    tenant_id=tenant_id,
                    attempt_id=payment_attempt.attempt_id,
                    provider=payment_attempt.provider,
                    provider_payment_id=prov_payment_id,
                )
                self._provider_mapping_repo.save(mapping)
                if (
                    payment_attempt.provider_payment_id
                    and payment_attempt.provider_payment_id != payment_attempt.attempt_id
                ):
                    alt_mapping = ProviderTransactionMapping(
                        mapping_id=f"map_{uuid.uuid4().hex[:16]}",
                        tenant_id=tenant_id,
                        attempt_id=payment_attempt.attempt_id,
                        provider=payment_attempt.provider,
                        provider_payment_id=payment_attempt.attempt_id,
                    )
                    self._provider_mapping_repo.save(alt_mapping)

            self._audit(
                AuditEventType.PAYMENT_CREATED,
                action,
                tenant_id,
                actor="payment_provider",
                data={
                    "payment_id": payment_attempt.attempt_id,
                    "status": payment_attempt.status.value,
                    "amount": str(action.amount),
                    "cart_id": cart.cart_id,
                },
                trace_id=trace_id,
            )

            if payment_attempt.status in (PaymentStatus.DECLINED, PaymentStatus.FAILED):
                self._release_cart_reservations(tenant_id, lines, action)
                self._release_daily_spend(
                    tenant_id,
                    action.agent_id,
                    action.amount.minor_units,
                    allocation_id=action.action_id,
                )
                if self._cart_repo is not None:
                    self._cart_repo.mark_active(
                        tenant_id, cart.cart_id, expected_claim_id=cart.checkout_claim_id
                    )
                self._audit(
                    AuditEventType.PAYMENT_FAILED,
                    action,
                    tenant_id,
                    actor="payment_provider",
                    data={
                        "payment_id": payment_attempt.attempt_id,
                        "status": payment_attempt.status.value,
                        "cart_id": cart.cart_id,
                    },
                    trace_id=trace_id,
                )
                if self._idempotency_store is not None and idempotency_key is not None:
                    self._save_execution_result(
                        tenant_id,
                        execution_claim,
                        IdempotencyRecord(
                            key=idempotency_key,
                            tenant_id=tenant_id,
                            operation_type="cart_checkout",
                            request_hash=action.action_id,
                            result_data={
                                "cart_id": cart.cart_id,
                                "payment_id": payment_attempt.attempt_id,
                                "status": "FAILED",
                                "decision": PolicyDecision.ALLOW.value,
                                "amount_minor": action.amount.minor_units,
                                "currency": action.amount.currency,
                                "action_id": action.action_id,
                                "approval_id": approval.approval_id
                                if approval is not None
                                else None,
                                "request_fingerprint": self._idempotency_fingerprint(
                                    action,
                                    "cart_checkout",
                                    cart_id=cart.cart_id,
                                    approval_id=(
                                        approval.approval_id if approval is not None else None
                                    ),
                                ),
                            },
                        ),
                    )
                return CartCheckoutResult(
                    action_id=action.action_id,
                    tenant_id=tenant_id,
                    status=ActionStatus.FAILED,
                    decision=PolicyDecision.ALLOW,
                    cart=cart,
                    payment=payment_attempt,
                    rejection_reason="Payment was declined by provider",
                )

            if payment_attempt.status is PaymentStatus.UNKNOWN:
                self._audit(
                    AuditEventType.PAYMENT_UNKNOWN,
                    action,
                    tenant_id,
                    actor="payment_provider",
                    data={
                        "payment_id": payment_attempt.attempt_id,
                        "status": "UNKNOWN",
                        "cart_id": cart.cart_id,
                    },
                    trace_id=trace_id,
                )
                # Persist pending orders below; never leave an unowned inventory reservation.

        # 3. One order per line, sharing the payment (§41, ADR-0006)
        payment_pending = payment_attempt.status in (
            PaymentStatus.CREATED,
            PaymentStatus.PENDING,
            PaymentStatus.UNKNOWN,
        )
        execution_status = (
            ActionStatus.FAILED
            if payment_attempt.status is PaymentStatus.UNKNOWN
            else ActionStatus.EXECUTING
            if payment_pending
            else ActionStatus.COMPLETED
        )
        orders = [
            Order(
                order_id=f"ord_{uuid.uuid4().hex[:16]}",
                tenant_id=tenant_id,
                merchant_id=merchant_id,
                buyer_id=action.principal_id,
                agent_id=action.agent_id,
                variant_id=item.variant_id,
                quantity=item.quantity,
                total_amount=variant.price.multiply(item.quantity),
                status=OrderStatus.PENDING_PAYMENT if payment_pending else OrderStatus.CONFIRMED,
                payment_attempt_id=payment_attempt.attempt_id,
            )
            for item, variant, _product, _inv in lines
        ]
        persisted_orders: list[Order] = []
        for order in orders:
            if self._order_repo is not None:
                try:
                    self._order_repo.save(tenant_id, order)
                except Exception as exc:
                    if execution_claim is not None:
                        self._compensate_captured_execution(
                            execution_claim,
                            action,
                            payment_attempt,
                            orders,
                            f"Order persistence failed after payment capture: {exc}",
                            trace_id,
                            cart,
                            approval,
                        )
                        raise
                    self._release_daily_spend(
                        tenant_id,
                        action.agent_id,
                        action.amount.minor_units,
                        allocation_id=action.action_id,
                    )
                    if self._cart_repo is not None:
                        self._cart_repo.mark_active(
                            tenant_id, cart.cart_id, expected_claim_id=cart.checkout_claim_id
                        )
                    if payment_attempt.status is PaymentStatus.CAPTURED:
                        try:
                            self._payment_provider.refund(
                                tenant_id=tenant_id,
                                attempt_id=payment_attempt.attempt_id,
                                amount=action.amount,
                                reason="Cart order persistence failure compensation",
                            )
                        except Exception:
                            logger.exception(
                                "Cart payment refund compensation failed",
                                extra={
                                    "action_id": action.action_id,
                                    "tenant_id": tenant_id,
                                    "attempt_id": payment_attempt.attempt_id,
                                },
                            )
                    self._rollback_persisted_cart_orders(
                        tenant_id,
                        persisted_orders,
                        reason="Saga compensation: cart checkout persistence failure",
                        action=action,
                        trace_id=trace_id,
                    )
                    self._release_cart_reservations(tenant_id, lines, action)
                    self._audit(
                        AuditEventType.ORDER_CANCELLED,
                        action,
                        tenant_id,
                        actor="order_service",
                        data={
                            "cart_id": cart.cart_id,
                            "order_id": order.order_id,
                            "reason": f"Order persistence failed after payment capture: {exc}",
                        },
                        trace_id=trace_id,
                    )
                    raise
            persisted_orders.append(order)

        checked_out_cart = cart
        if self._cart_repo is not None:
            try:
                if not payment_pending and (
                    not cart.checkout_claim_id
                    or not self._cart_repo.mark_checked_out(
                        tenant_id, cart.cart_id, expected_claim_id=cart.checkout_claim_id
                    )
                ):
                    raise IdempotencyInProgressError("Cart ownership changed before completion")
                checked_out_cart = self._cart_repo.get(tenant_id, cart.cart_id) or cart
            except Exception as exc:
                if execution_claim is not None:
                    self._compensate_captured_execution(
                        execution_claim,
                        action,
                        payment_attempt,
                        orders,
                        f"Cart save failed: {exc}",
                        trace_id,
                        cart,
                        approval,
                    )
                    raise
                if payment_attempt.status is PaymentStatus.CAPTURED:
                    try:
                        self._payment_provider.refund(
                            tenant_id=tenant_id,
                            attempt_id=payment_attempt.attempt_id,
                            amount=action.amount,
                            reason="Cart checkout persistence failure compensation",
                        )
                    except Exception:
                        logger.exception(
                            "Cart payment refund compensation failed after cart save failure",
                            extra={
                                "action_id": action.action_id,
                                "tenant_id": tenant_id,
                                "attempt_id": payment_attempt.attempt_id,
                            },
                        )
                self._release_daily_spend(
                    tenant_id,
                    action.agent_id,
                    action.amount.minor_units,
                    allocation_id=action.action_id,
                )
                if self._cart_repo is not None:
                    with contextlib.suppress(Exception):
                        self._cart_repo.mark_active(
                            tenant_id, cart.cart_id, expected_claim_id=cart.checkout_claim_id
                        )
                self._rollback_persisted_cart_orders(
                    tenant_id,
                    orders,
                    reason="Saga compensation: cart checkout persistence failure",
                    action=action,
                    trace_id=trace_id,
                )
                self._release_cart_reservations(tenant_id, lines, action)
                self._audit(
                    AuditEventType.ORDER_CANCELLED,
                    action,
                    tenant_id,
                    actor="order_service",
                    data={"cart_id": cart.cart_id, "reason": f"Cart save failed: {exc}"},
                    trace_id=trace_id,
                )
                raise

        for order in orders:
            self._audit(
                AuditEventType.ORDER_CREATED,
                action,
                tenant_id,
                actor="order_service",
                data={
                    "order_id": order.order_id,
                    "status": order.status.value,
                    "cart_id": cart.cart_id,
                },
                trace_id=trace_id,
            )

        if self._idempotency_store is not None and idempotency_key is not None:
            self._save_execution_result(
                tenant_id,
                execution_claim,
                IdempotencyRecord(
                    key=idempotency_key,
                    tenant_id=tenant_id,
                    operation_type="cart_checkout",
                    request_hash=action.action_id,
                    result_data={
                        "cart_id": cart.cart_id,
                        "order_ids": [order.order_id for order in orders],
                        "payment_id": payment_attempt.attempt_id,
                        "status": execution_status.value,
                        "decision": PolicyDecision.ALLOW.value,
                        "amount_minor": action.amount.minor_units,
                        "currency": action.amount.currency,
                        "action_id": action.action_id,
                        "approval_id": approval.approval_id if approval is not None else None,
                        "request_fingerprint": self._idempotency_fingerprint(
                            action,
                            "cart_checkout",
                            cart_id=cart.cart_id,
                            approval_id=(approval.approval_id if approval is not None else None),
                        ),
                    },
                ),
            )

        # Daily spend was already pre-allocated before payment execution

        return CartCheckoutResult(
            action_id=action.action_id,
            tenant_id=tenant_id,
            status=execution_status,
            decision=PolicyDecision.ALLOW,
            cart=checked_out_cart,
            orders=tuple(orders),
            payment=payment_attempt,
            approval=approval,
            decision_summary=decision_summary,
            rejection_reason=(
                "Payment gateway timeout; pending reconciliation"
                if payment_attempt.status is PaymentStatus.UNKNOWN
                else None
            ),
        )
