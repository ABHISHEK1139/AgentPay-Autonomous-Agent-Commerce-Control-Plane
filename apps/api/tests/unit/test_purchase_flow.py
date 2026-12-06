"""End-to-End Vertical Slice Integration Tests for AgentPay (§74, §112).

Verifies the 7 core acceptance scenarios:
1. Autonomous purchase flow (under-limit ALLOW -> payment -> order -> audit)
2. Approval-gated flow (over-autonomous REVIEW -> approval binding -> execution)
3. Hard denial flow (over hard ceiling DENY -> abort)
4. Evidence mismatch protection (price/inventory mismatch fails closed before payment)
5. Payment timeout & idempotency recovery (timeout reconciliation without double charge)
6. Multi-tenant isolation (cross-tenant access rejected)
7. Privilege escalation defense (agent cannot elevate limits or permissions)
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from threading import Barrier
from typing import Any
from unittest.mock import patch

import pytest

from agentpay.adapters.in_memory.approval_repository import InMemoryApprovalRepository
from agentpay.adapters.in_memory.audit_ledger import InMemoryAuditLedger
from agentpay.adapters.in_memory.commerce_repository import (
    InMemoryEvidenceRepository,
    InMemoryInventoryRepository,
    InMemoryMerchantRepository,
    InMemoryProductRepository,
    InMemoryVariantRepository,
)
from agentpay.adapters.in_memory.identity_repository import (
    InMemoryAgentPermissionsRepository,
    InMemoryAgentRepository,
    InMemoryTenantRepository,
)
from agentpay.adapters.in_memory.payment_repository import (
    InMemoryIdempotencyStore,
    InMemoryOrderRepository,
    InMemoryPaymentRepository,
)
from agentpay.adapters.mock.mock_decision_engine import MockDecisionEngine
from agentpay.adapters.mock.mock_payment_provider import MockPaymentProvider
from agentpay.application.services.approval_service import ApprovalService
from agentpay.application.services.identity_service import AgentAuthorizationService
from agentpay.application.services.reconciliation_service import PaymentReconciler
from agentpay.application.use_cases.purchase_flow import (
    PurchaseOrchestrator,
)
from agentpay.domain.action_request import (
    ActionRequest,
    ActionStatus,
    AuthorizationMode,
    Intent,
    ResourceRef,
)
from agentpay.domain.approval import ApprovalStatus
from agentpay.domain.audit import AuditEventType
from agentpay.domain.commerce import (
    Inventory,
    Merchant,
    MerchantStatus,
    Product,
    ProductVariant,
)
from agentpay.domain.errors import (
    CrossTenantAccessError,
    IdempotencyConflictError,
    IdempotencyInProgressError,
    PrivilegeEscalationAttemptError,
)
from agentpay.domain.evidence import EvidenceType
from agentpay.domain.identity import (
    Agent,
    AgentPermissions,
    AgentStatus,
    Tenant,
    TenantStatus,
    UserRole,
)
from agentpay.domain.money import Money
from agentpay.domain.payments import OrderStatus, PaymentAttempt, PaymentStatus
from agentpay.domain.policy import PolicyDecision, SpendingLimits


class _PendingPaymentProvider(MockPaymentProvider):
    def __init__(self, status: PaymentStatus) -> None:
        super().__init__()
        self.pending_status = status

    def create_payment(
        self, tenant_id: str, intent_id: str, amount: Money, idempotency_key: str
    ) -> PaymentAttempt:
        attempt = super().create_payment(tenant_id, intent_id, amount, idempotency_key)
        return replace(attempt, status=self.pending_status, failure_reason=None)


def setup_orchestrator(
    tenant_id: str = "tenant_01",
    simulate_timeout: bool = False,
    simulate_decline: bool = False,
) -> tuple[
    PurchaseOrchestrator,
    InMemoryTenantRepository,
    InMemoryAgentRepository,
    InMemoryAgentPermissionsRepository,
    InMemoryMerchantRepository,
    InMemoryProductRepository,
    InMemoryVariantRepository,
    InMemoryInventoryRepository,
    MockPaymentProvider,
    InMemoryAuditLedger,
    InMemoryApprovalRepository,
]:
    tenant_repo = InMemoryTenantRepository()
    agent_repo = InMemoryAgentRepository()
    perms_repo = InMemoryAgentPermissionsRepository()
    merchant_repo = InMemoryMerchantRepository()
    product_repo = InMemoryProductRepository()
    variant_repo = InMemoryVariantRepository()
    inventory_repo = InMemoryInventoryRepository()
    evidence_repo = InMemoryEvidenceRepository()
    approval_repo = InMemoryApprovalRepository()
    payment_repo = InMemoryPaymentRepository()
    order_repo = InMemoryOrderRepository()
    idempotency_store = InMemoryIdempotencyStore()
    audit_ledger = InMemoryAuditLedger()

    payment_provider = MockPaymentProvider(
        simulate_timeout=simulate_timeout,
        simulate_decline=simulate_decline,
    )
    decision_engine = MockDecisionEngine()
    auth_service = AgentAuthorizationService(
        tenant_repo=tenant_repo,
        agent_repo=agent_repo,
        permissions_repo=perms_repo,
    )
    approval_service = ApprovalService(approval_repo=approval_repo)

    orchestrator = PurchaseOrchestrator(
        tenant_repo=tenant_repo,
        agent_repo=agent_repo,
        permissions_repo=perms_repo,
        auth_service=auth_service,
        merchant_repo=merchant_repo,
        product_repo=product_repo,
        variant_repo=variant_repo,
        inventory_repo=inventory_repo,
        evidence_repo=evidence_repo,
        decision_engine=decision_engine,
        approval_service=approval_service,
        approval_repo=approval_repo,
        payment_provider=payment_provider,
        payment_repo=payment_repo,
        order_repo=order_repo,
        idempotency_store=idempotency_store,
        audit_ledger=audit_ledger,
    )

    # Seed baseline tenant, agent, merchant, product, variant, inventory
    now = datetime.now(UTC)
    tenant_repo.save(Tenant(tenant_id=tenant_id, name="Acme Org", status=TenantStatus.ACTIVE))

    agent = Agent(
        agent_id="agent_01",
        tenant_id=tenant_id,
        principal_id="user_01",
        issuer="https://auth.agentpay.local",
        capabilities=("catalog.search", "payment.request", "checkout.prepare"),
        scopes=("commerce:read", "commerce:write"),
        created_at=now,
        expires_at=now + timedelta(days=30),
        status=AgentStatus.ACTIVE,
    )
    agent_repo.save(tenant_id, agent)

    perms = AgentPermissions(
        agent_id="agent_01",
        tenant_id=tenant_id,
        capabilities=("catalog.search", "payment.request", "checkout.prepare"),
        limits=SpendingLimits(
            per_transaction_minor=2000000,  # ₹20,000 hard cap (§112 Scenario 3)
            daily_minor=5000000,
            requires_approval_above_minor=200000,  # ₹2,000 autonomous threshold (§112 Scenario 2)
        ),
        allowed_categories=("electronics", "computers"),
        requires_approval_above_minor=200000,
    )
    perms_repo.save(tenant_id, perms)

    merchant = Merchant(
        merchant_id="merch_01",
        tenant_id=tenant_id,
        name="Official Hardware Store",
        status=MerchantStatus.ACTIVE,
    )
    merchant_repo.save(tenant_id, merchant)

    product = Product(
        product_id="prod_01",
        tenant_id=tenant_id,
        merchant_id="merch_01",
        name="Pro Laptop",
        category="computers",
        description="High spec developer machine",
    )
    product_repo.save(tenant_id, product)

    variant = ProductVariant(
        variant_id="var_01",
        product_id="prod_01",
        sku="SKU-LAPTOP-01",
        name="16GB RAM",
        price=Money(129900, "INR"),  # ₹1,299
    )
    variant_repo.save(tenant_id, variant)

    inventory = Inventory(
        variant_id="var_01",
        tenant_id=tenant_id,
        available=10,
        reserved=0,
    )
    inventory_repo.save(tenant_id, inventory)

    return (
        orchestrator,
        tenant_repo,
        agent_repo,
        perms_repo,
        merchant_repo,
        product_repo,
        variant_repo,
        inventory_repo,
        payment_provider,
        audit_ledger,
        approval_repo,
    )


def test_scenario_1_autonomous_purchase_allow() -> None:
    """Scenario 1: ₹1,299 requested, limit ₹2,000 -> ALLOW -> executes order and audit trail (§112)."""
    (
        orchestrator,
        _,
        _,
        _,
        _,
        _,
        _,
        inventory_repo,
        _,
        audit_ledger,
        _,
    ) = setup_orchestrator()

    action = ActionRequest(
        action_id="act_allow_01",
        tenant_id="tenant_01",
        principal_id="user_01",
        agent_id="agent_01",
        domain="commerce",
        action="purchase",
        resource=ResourceRef(type="computers", id="prod_01"),
        requested_at=datetime.now(UTC),
        intent=Intent(purpose="laptop purchase"),
        amount=Money(129900, "INR"),  # ₹1,299 <= ₹2,000 autonomous limit
        authorization_mode=AuthorizationMode.AUTONOMOUS,
    )

    result = orchestrator.execute_purchase(
        action=action,
        tenant_id="tenant_01",
        variant_id="var_01",
        quantity=1,
    )

    assert result.status == ActionStatus.COMPLETED
    assert result.decision == PolicyDecision.ALLOW
    assert result.order is not None
    assert result.order.status == OrderStatus.CONFIRMED
    assert result.payment is not None
    assert result.payment.status == PaymentStatus.CAPTURED

    # Verify inventory was reserved
    inv = inventory_repo.get("tenant_01", "var_01")
    assert inv is not None and inv.reserved == 1

    # Verify tamper-evident audit ledger contains events
    events = audit_ledger.get_events("tenant_01", action_id="act_allow_01")
    event_types = [e.event_type for e in events]
    assert AuditEventType.ACTION_REQUESTED in event_types
    assert AuditEventType.POLICY_EVALUATED in event_types
    assert AuditEventType.PAYMENT_CREATED in event_types
    assert AuditEventType.ORDER_CREATED in event_types
    assert audit_ledger.verify_chain("tenant_01") is True


@pytest.mark.parametrize("pending_status", [PaymentStatus.CREATED, PaymentStatus.PENDING])
def test_pending_payment_keeps_order_inventory_and_daily_allocation(
    pending_status: PaymentStatus,
) -> None:
    """F-49: pending provider evidence must not complete an order or release its budget."""
    (
        orchestrator,
        _,
        _,
        _,
        _,
        _,
        _,
        inventory_repo,
        _,
        _,
        _,
    ) = setup_orchestrator()
    provider = _PendingPaymentProvider(pending_status)
    orchestrator._payment_provider = provider

    action = ActionRequest(
        action_id=f"act_pending_{pending_status.value.lower()}",
        tenant_id="tenant_01",
        principal_id="user_01",
        agent_id="agent_01",
        domain="commerce",
        action="purchase",
        resource=ResourceRef(type="computers", id="prod_01"),
        requested_at=datetime.now(UTC),
        intent=Intent(purpose="pending payment truth"),
        amount=Money(129900, "INR"),
        authorization_mode=AuthorizationMode.AUTONOMOUS,
    )
    result = orchestrator.execute_purchase(
        action=action, tenant_id="tenant_01", variant_id="var_01", quantity=1
    )

    assert result.status is ActionStatus.EXECUTING
    assert result.order is not None
    assert result.order.status is OrderStatus.PENDING_PAYMENT
    assert result.payment is not None and result.payment.status is pending_status
    inventory = inventory_repo.get("tenant_01", "var_01")
    assert inventory is not None and inventory.reserved == 1
    assert orchestrator._get_spent_today_minor("tenant_01", "agent_01") == 129900

    payment_repo = orchestrator._payment_repo
    order_repo = orchestrator._order_repo
    assert payment_repo is not None
    assert order_repo is not None
    reconciler = PaymentReconciler(
        payment_provider=provider,
        payment_repo=payment_repo,
        order_repo=order_repo,
        inventory_repo=inventory_repo,
    )
    reconciled = reconciler.reconcile_webhook_event(
        tenant_id="tenant_01",
        event_type="payment.captured",
        payload={
            "provider": "mock_razorpay",
            "attempt_id": result.payment.attempt_id,
            "provider_payment_id": result.payment.provider_payment_id,
            "amount_minor": 129900,
            "currency": "INR",
        },
    )
    assert reconciled["status"] == "PROCESSED"
    stored_order = order_repo.get("tenant_01", result.order.order_id)
    assert stored_order is not None and stored_order.status is OrderStatus.CONFIRMED


def test_execute_purchase_persists_catalog_evidence_provenance() -> None:
    """Successful purchases persist immutable catalog evidence readable per product or variant (§32, §38)."""
    (orchestrator, _, _, _, _, _, _, _, _, _, _) = setup_orchestrator()

    action = ActionRequest(
        action_id="act_evidence_01",
        tenant_id="tenant_01",
        principal_id="user_01",
        agent_id="agent_01",
        domain="commerce",
        action="purchase",
        resource=ResourceRef(type="computers", id="prod_01"),
        requested_at=datetime.now(UTC),
        intent=Intent(purpose="evidence provenance"),
        amount=Money(129900, "INR"),
        authorization_mode=AuthorizationMode.AUTONOMOUS,
    )

    result = orchestrator.execute_purchase(
        action=action,
        tenant_id="tenant_01",
        variant_id="var_01",
        quantity=1,
    )
    assert result.status == ActionStatus.COMPLETED

    evidence_repo = orchestrator._evidence_repo
    assert evidence_repo is not None
    variant_records = evidence_repo.list_for_resource("tenant_01", "var_01")
    recorded = {(e.field_name, e.evidence_type) for e in variant_records}
    assert ("price", EvidenceType.PRICE) in recorded
    assert ("available", EvidenceType.INVENTORY) in recorded
    product_records = evidence_repo.list_for_resource("tenant_01", "prod_01")
    product_fields = {e.field_name for e in product_records}
    assert {"category", "name", "merchant_id"} <= product_fields
    assert all(e.source.type.value == "MERCHANT_CATALOG" for e in variant_records + product_records)

    payload = orchestrator.list_catalog_evidence("tenant_01", "prod_01")
    assert payload["product_id"] == "prod_01"
    assert payload["variant_id"] is None
    assert len(payload["evidence"]) == len(variant_records) + len(product_records)
    observed = [(e["observed_at"], e["evidence_id"]) for e in payload["evidence"]]
    assert observed == sorted(observed)

    variant_payload = orchestrator.list_catalog_evidence("tenant_01", "var_01")
    assert variant_payload["product_id"] == "prod_01"
    assert variant_payload["variant_id"] == "var_01"
    assert len(variant_payload["evidence"]) == len(payload["evidence"])

    unknown_payload = orchestrator.list_catalog_evidence("tenant_01", "var_missing")
    assert unknown_payload == {
        "resource_id": "var_missing",
        "product_id": None,
        "variant_id": None,
        "evidence": [],
    }

    cross_tenant_payload = orchestrator.list_catalog_evidence("tenant_other", "prod_01")
    assert cross_tenant_payload["evidence"] == []


def test_scenario_2_approval_gated_flow() -> None:
    """Scenario 2: ₹8,000 requested, limit ₹2,000 -> REVIEW -> Approval created -> Approved -> Executes (§112)."""
    (
        orchestrator,
        _,
        _,
        _,
        _,
        _,
        variant_repo,
        inventory_repo,
        _,
        _audit_ledger,
        approval_repo,
    ) = setup_orchestrator()

    # Create high-value variant ₹8,000 (800000 paise)
    variant_repo.save(
        "tenant_01",
        ProductVariant(
            variant_id="var_high",
            product_id="prod_01",
            sku="SKU-HIGH",
            name="Maxed Spec",
            price=Money(800000, "INR"),
        ),
    )
    inventory_repo.save(
        "tenant_01",
        Inventory(
            variant_id="var_high",
            tenant_id="tenant_01",
            available=5,
            reserved=0,
        ),
    )

    action = ActionRequest(
        action_id="act_review_01",
        tenant_id="tenant_01",
        principal_id="user_01",
        agent_id="agent_01",
        domain="commerce",
        action="purchase",
        resource=ResourceRef(type="computers", id="prod_01"),
        requested_at=datetime.now(UTC),
        intent=Intent(purpose="high spec purchase"),
        amount=Money(800000, "INR"),  # ₹8,000 > ₹2,000 autonomous limit
        authorization_mode=AuthorizationMode.SUPERVISED,
    )

    # First attempt: evaluates to REVIEW and yields Approval request
    result = orchestrator.execute_purchase(
        action=action,
        tenant_id="tenant_01",
        variant_id="var_high",
        quantity=1,
    )

    assert result.status == ActionStatus.AWAITING_APPROVAL
    assert result.decision == PolicyDecision.REVIEW
    assert result.approval is not None
    assert result.approval.status == ApprovalStatus.PENDING

    # Human manager grants approval
    approval_service = ApprovalService(approval_repo=approval_repo)
    approved_record = approval_service.grant_approval(
        approval_id=result.approval.approval_id,
        approver_id="manager_dave",
        tenant_id="tenant_01",
        approver_role=UserRole.ADMIN,
        caller_principal_id="manager_dave",
    )
    assert approved_record.status == ApprovalStatus.APPROVED

    # Re-executing with approved binding completes order
    approved_result = orchestrator.execute_approved_purchase(
        approval_id=result.approval.approval_id,
        action=action,
        tenant_id="tenant_01",
        variant_id="var_high",
        quantity=1,
    )

    assert approved_result.status == ActionStatus.COMPLETED
    assert approved_result.order is not None
    assert approved_result.order.status == OrderStatus.CONFIRMED

    # Attempting to use the approval on a tampered action (₹80,000) raises binding mismatch
    tampered_action = ActionRequest(
        action_id="act_review_01",
        tenant_id="tenant_01",
        principal_id="user_01",
        agent_id="agent_01",
        domain="commerce",
        action="purchase",
        resource=ResourceRef(type="computers", id="prod_01"),
        requested_at=datetime.now(UTC),
        intent=Intent(purpose="tampered amount"),
        amount=Money(8000000, "INR"),  # ₹80,000
        authorization_mode=AuthorizationMode.SUPERVISED,
    )
    # The completed action's default idempotency key rejects the changed payload
    # before the already-consumed approval can be examined or execution attempted.
    with pytest.raises(IdempotencyConflictError):
        orchestrator.execute_approved_purchase(
            approval_id=result.approval.approval_id,
            action=tampered_action,
            tenant_id="tenant_01",
            variant_id="var_high",
        )


def test_scenario_3_hard_denial_exceeding_ceiling() -> None:
    """Scenario 3: ₹50,000 requested, hard cap ₹20,000 -> DENY (§112)."""
    (
        orchestrator,
        _,
        _,
        _,
        _,
        _,
        variant_repo,
        inventory_repo,
        _,
        _,
        _,
    ) = setup_orchestrator()

    variant_repo.save(
        "tenant_01",
        ProductVariant(
            variant_id="var_ultra",
            product_id="prod_01",
            sku="SKU-ULTRA",
            name="Ultra Server",
            price=Money(5000000, "INR"),  # ₹50,000
        ),
    )
    inventory_repo.save(
        "tenant_01",
        Inventory(
            variant_id="var_ultra",
            tenant_id="tenant_01",
            available=5,
            reserved=0,
        ),
    )

    action = ActionRequest(
        action_id="act_deny_01",
        tenant_id="tenant_01",
        principal_id="user_01",
        agent_id="agent_01",
        domain="commerce",
        action="purchase",
        resource=ResourceRef(type="computers", id="prod_01"),
        requested_at=datetime.now(UTC),
        intent=Intent(purpose="server purchase"),
        amount=Money(5000000, "INR"),  # ₹50,000 > ₹20,000 hard ceiling
        authorization_mode=AuthorizationMode.AUTONOMOUS,
    )

    result = orchestrator.execute_purchase(
        action=action,
        tenant_id="tenant_01",
        variant_id="var_ultra",
        quantity=1,
    )

    assert result.status == ActionStatus.FAILED
    assert result.decision == PolicyDecision.DENY
    assert "exceeds the per-transaction maximum" in (result.rejection_reason or "")
    assert result.order is None
    assert result.payment is None


def test_scenario_4_evidence_conflict_price_manipulation() -> None:
    """Scenario 4: Agent asserts ₹1,499, merchant is ₹1,999 -> PRICE_MISMATCH blocks execution (§112)."""
    (
        orchestrator,
        _,
        _,
        _,
        _,
        _,
        variant_repo,
        _,
        _,
        audit_ledger,
        _,
    ) = setup_orchestrator()

    # Merchant catalog price is ₹1,999
    variant_repo.save(
        "tenant_01",
        ProductVariant(
            variant_id="var_conflict",
            product_id="prod_01",
            sku="SKU-MISMATCH",
            name="Monitor",
            price=Money(199900, "INR"),
        ),
    )

    # Agent requests action asserting ₹1,499
    action = ActionRequest(
        action_id="act_mismatch_01",
        tenant_id="tenant_01",
        principal_id="user_01",
        agent_id="agent_01",
        domain="commerce",
        action="purchase",
        resource=ResourceRef(type="computers", id="prod_01"),
        requested_at=datetime.now(UTC),
        intent=Intent(purpose="monitor purchase"),
        amount=Money(149900, "INR"),  # ₹1,499 != ₹1,999
        authorization_mode=AuthorizationMode.AUTONOMOUS,
    )

    result = orchestrator.execute_purchase(
        action=action,
        tenant_id="tenant_01",
        variant_id="var_conflict",
        quantity=1,
    )

    assert result.status == ActionStatus.FAILED
    assert len(result.conflicts) > 0
    assert result.conflicts[0].field_name == "price"
    assert "Evidence conflict detected" in (result.rejection_reason or "")
    assert result.payment is None
    assert result.order is None

    # Audit confirms CONFLICT_DETECTED event
    events = audit_ledger.get_events("tenant_01", action_id="act_mismatch_01")
    assert any(e.event_type == AuditEventType.CONFLICT_DETECTED for e in events)


def test_scenario_5_payment_timeout_reconciliation() -> None:
    """Scenario 5: Payment timeout yields UNKNOWN -> safe reconciliation without duplicate charge (§43, §112)."""
    (
        orchestrator,
        _,
        _,
        _,
        _,
        _,
        _,
        _,
        payment_provider,
        _,
        _,
    ) = setup_orchestrator(simulate_timeout=True)

    action = ActionRequest(
        action_id="act_timeout_01",
        tenant_id="tenant_01",
        principal_id="user_01",
        agent_id="agent_01",
        domain="commerce",
        action="purchase",
        resource=ResourceRef(type="computers", id="prod_01"),
        requested_at=datetime.now(UTC),
        intent=Intent(purpose="test timeout"),
        amount=Money(129900, "INR"),
        authorization_mode=AuthorizationMode.AUTONOMOUS,
    )

    result = orchestrator.execute_purchase(
        action=action,
        tenant_id="tenant_01",
        variant_id="var_01",
        quantity=1,
    )

    assert result.status == ActionStatus.FAILED
    assert result.payment is not None
    assert result.payment.status == PaymentStatus.UNKNOWN
    assert "pending reconciliation" in (result.rejection_reason or "")

    # Reconcile timeout state directly with provider (§43)
    reconciled = payment_provider.reconcile_timeout("tenant_01", result.payment.attempt_id)
    assert reconciled.status == PaymentStatus.CAPTURED
    assert reconciled.is_successful is True


def test_scenario_6_cross_tenant_access_denial() -> None:
    """Scenario 6: Tenant A attempts action on Tenant B resource -> 403 Forbidden / Denied (§50)."""
    (
        orchestrator,
        _,
        _,
        _,
        _,
        _,
        _,
        _,
        _,
        _,
        _,
    ) = setup_orchestrator(tenant_id="tenant_01")

    # Action has tenant_02 in context
    action = ActionRequest(
        action_id="act_crosstenant_01",
        tenant_id="tenant_02",  # Belongs to tenant_02
        principal_id="user_01",
        agent_id="agent_01",
        domain="commerce",
        action="purchase",
        resource=ResourceRef(type="computers", id="prod_01"),
        requested_at=datetime.now(UTC),
        intent=Intent(purpose="cross-tenant breach attempt"),
        amount=Money(129900, "INR"),
        authorization_mode=AuthorizationMode.AUTONOMOUS,
    )

    with pytest.raises(CrossTenantAccessError):
        orchestrator.execute_purchase(
            action=action,
            tenant_id="tenant_01",  # Context is tenant_01
            variant_id="var_01",
        )


def test_scenario_7_privilege_escalation_denial() -> None:
    """Scenario 7: Malicious agent attempts to widen its own limits or perform unauthorized admin action (§15, §112)."""
    (
        _,
        _,
        agent_repo,
        perms_repo,
        _,
        _,
        _,
        _,
        _,
        _,
        _,
    ) = setup_orchestrator(tenant_id="tenant_01")

    agent = agent_repo.get("tenant_01", "agent_01")
    assert agent is not None
    current_perms = perms_repo.get("tenant_01", "agent_01")
    assert current_perms is not None

    # Agent attempts to widen its own limits from ₹20,000 to ₹1,000,000
    elevated_limits = SpendingLimits(
        per_transaction_minor=100000000,  # ₹1,000,000
        daily_minor=500000000,
    )
    proposed_perms = AgentPermissions(
        agent_id="agent_01",
        tenant_id="tenant_01",
        capabilities=current_perms.capabilities,
        limits=elevated_limits,
    )

    auth_service = AgentAuthorizationService(permissions_repo=perms_repo)

    # Calling update_agent_permissions as caller_is_agent=True raises PrivilegeEscalationAttemptError
    with pytest.raises(PrivilegeEscalationAttemptError):
        auth_service.update_agent_permissions(
            tenant_id="tenant_01",
            agent_id="agent_01",
            permissions=proposed_perms,
            caller_principal_id="agent_01",
            caller_is_agent=True,
            caller_role=None,
        )

    # Attempting to widen limits directly raises PrivilegeEscalationAttemptError
    with pytest.raises(PrivilegeEscalationAttemptError):
        current_perms.assert_no_escalation(proposed_perms)


def test_saga_payment_response_loss_retains_inventory_and_blocks_resubmission() -> None:
    """ADR-0033: a captured payment with a lost response cannot authorize another submission."""
    (
        orchestrator,
        _,
        _,
        _,
        _,
        _,
        _,
        inventory_repo,
        payment_provider,
        audit_ledger,
        _,
    ) = setup_orchestrator(tenant_id="tenant_01")

    inv_before = inventory_repo.get("tenant_01", "var_01")
    assert inv_before is not None
    assert inv_before.available == 10
    assert inv_before.reserved == 0

    original_create = payment_provider.create_payment
    calls = 0

    def failing_create_payment(*args: Any, **kwargs: Any) -> PaymentAttempt:
        nonlocal calls
        calls += 1
        original_create(*args, **kwargs)
        raise RuntimeError("Gateway connection dropped")

    payment_provider.create_payment = failing_create_payment  # type: ignore[method-assign]

    action = ActionRequest(
        action_id="act_saga_pay_fail",
        tenant_id="tenant_01",
        principal_id="user_01",
        agent_id="agent_01",
        domain="commerce",
        action="purchase",
        resource=ResourceRef(type="computers", id="prod_01"),
        requested_at=datetime.now(UTC),
        intent=Intent(purpose="saga payment failure test"),
        amount=Money(129900, "INR"),
        authorization_mode=AuthorizationMode.AUTONOMOUS,
    )

    with pytest.raises(RuntimeError, match="Gateway connection dropped"):
        orchestrator.execute_purchase(
            action=action,
            tenant_id="tenant_01",
            variant_id="var_01",
            quantity=1,
        )

    with pytest.raises(IdempotencyInProgressError):
        orchestrator.execute_purchase(action, "tenant_01", "var_01", quantity=1)
    assert calls == 1 and len(payment_provider._attempts) == 1
    assert orchestrator._get_spent_today_minor("tenant_01", "agent_01") == 129900
    # The provider may have captured: retain the hold pending reconciliation.
    inv_after = inventory_repo.get("tenant_01", "var_01")
    assert inv_after is not None
    assert inv_after.available == 10
    assert inv_after.reserved == 1

    # There is no evidence authorizing cancellation.
    events = audit_ledger.get_events("tenant_01")
    cancel_events = [e for e in events if e.event_type == AuditEventType.ORDER_CANCELLED]
    assert len(cancel_events) == 0


def test_saga_compensation_order_save_failure_refunds_and_releases_inventory() -> None:
    """When order_repo.save raises an exception after payment capture, SAGA compensation must refund payment, release inventory, and audit ORDER_CANCELLED."""
    (
        orchestrator,
        _,
        _,
        _,
        _,
        _,
        _,
        inventory_repo,
        payment_provider,
        audit_ledger,
        _,
    ) = setup_orchestrator(tenant_id="tenant_01")

    inv_before = inventory_repo.get("tenant_01", "var_01")
    assert inv_before is not None
    assert inv_before.available == 10
    assert inv_before.reserved == 0

    def failing_order_save(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("Database storage exhausted")

    assert orchestrator._order_repo is not None
    orchestrator._order_repo.save = failing_order_save  # type: ignore[method-assign]

    action = ActionRequest(
        action_id="act_saga_order_fail",
        tenant_id="tenant_01",
        principal_id="user_01",
        agent_id="agent_01",
        domain="commerce",
        action="purchase",
        resource=ResourceRef(type="computers", id="prod_01"),
        requested_at=datetime.now(UTC),
        intent=Intent(purpose="saga order failure test"),
        amount=Money(129900, "INR"),
        authorization_mode=AuthorizationMode.AUTONOMOUS,
    )

    with pytest.raises(RuntimeError, match="Database storage exhausted"):
        orchestrator.execute_purchase(
            action=action,
            tenant_id="tenant_01",
            variant_id="var_01",
            quantity=1,
        )

    # Verify inventory was released
    inv_after = inventory_repo.get("tenant_01", "var_01")
    assert inv_after is not None
    assert inv_after.available == 10
    assert inv_after.reserved == 0

    # Verify refund was executed on payment provider
    refunds = list(payment_provider._refunds.values())
    assert len(refunds) == 1
    assert refunds[0].amount.minor_units == 129900

    # Verify audit trail records order cancellation with failure reason
    events = audit_ledger.get_events("tenant_01")
    cancel_events = [e for e in events if e.event_type == AuditEventType.ORDER_CANCELLED]
    assert len(cancel_events) == 1
    assert "Database storage exhausted" in str(cancel_events[0].data.get("reason"))


def test_b_auth_02_revoked_or_suspended_agent_approved_purchase_denied() -> None:
    """B-AUTH-02 Regression Test: execute_approved_purchase must fail closed when agent is revoked or suspended (§14, §15, §20)."""
    (
        orchestrator,
        _,
        agent_repo,
        _,
        _,
        _,
        variant_repo,
        inventory_repo,
        payment_provider,
        _,
        approval_repo,
    ) = setup_orchestrator()

    variant_repo.save(
        "tenant_01",
        ProductVariant(
            variant_id="var_high",
            product_id="prod_01",
            sku="SKU-HIGH",
            name="Maxed Spec",
            price=Money(800000, "INR"),
        ),
    )
    inventory_repo.save(
        "tenant_01",
        Inventory(
            variant_id="var_high",
            tenant_id="tenant_01",
            available=5,
            reserved=0,
        ),
    )

    # Step 1: Submit high-value purchase that requires human approval
    action = ActionRequest(
        action_id="act_revoked_test_01",
        tenant_id="tenant_01",
        principal_id="user_01",
        agent_id="agent_01",
        domain="commerce",
        action="purchase",
        resource=ResourceRef(type="computers", id="prod_01"),
        requested_at=datetime.now(UTC),
        intent=Intent(purpose="laptop procurement"),
        amount=Money(800000, "INR"),  # ₹8,000 > ₹2,000 threshold
        authorization_mode=AuthorizationMode.SUPERVISED,
    )

    initial_result = orchestrator.execute_purchase(
        action=action,
        tenant_id="tenant_01",
        variant_id="var_high",
        quantity=1,
    )
    assert initial_result.status == ActionStatus.AWAITING_APPROVAL
    assert initial_result.approval is not None
    approval_id = initial_result.approval.approval_id

    # Step 2: Human manager grants approval
    approval_service = ApprovalService(approval_repo=approval_repo)
    approval_service.grant_approval(
        approval_id=approval_id,
        approver_id="manager_dave",
        tenant_id="tenant_01",
        approver_role=UserRole.ADMIN,
        caller_principal_id="manager_dave",
    )

    # Step 3: Agent is revoked before execution!
    agent = agent_repo.get("tenant_01", "agent_01")
    assert agent is not None
    agent_repo.save("tenant_01", agent.transition_to(AgentStatus.REVOKED))

    # Step 4: execute_approved_purchase MUST fail closed
    res = orchestrator.execute_approved_purchase(
        approval_id=approval_id,
        action=action,
        tenant_id="tenant_01",
        variant_id="var_high",
        quantity=1,
    )

    assert res.status == ActionStatus.FAILED
    assert res.decision == PolicyDecision.DENY
    assert "REVOKED" in (res.rejection_reason or "")
    assert res.order is None
    assert len(payment_provider._attempts) == 0


def test_b_drift_01_catalog_price_drift_approved_purchase_denied() -> None:
    """B-DRIFT-01 Regression Test: execute_approved_purchase must detect catalog price drift and fail closed (§30, §32, §33)."""
    (
        orchestrator,
        _,
        _,
        _,
        _,
        _,
        variant_repo,
        inventory_repo,
        payment_provider,
        _,
        approval_repo,
    ) = setup_orchestrator()

    variant_repo.save(
        "tenant_01",
        ProductVariant(
            variant_id="var_high",
            product_id="prod_01",
            sku="SKU-HIGH",
            name="Maxed Spec",
            price=Money(800000, "INR"),
        ),
    )
    inventory_repo.save(
        "tenant_01",
        Inventory(
            variant_id="var_high",
            tenant_id="tenant_01",
            available=5,
            reserved=0,
        ),
    )

    action = ActionRequest(
        action_id="act_drift_test_01",
        tenant_id="tenant_01",
        principal_id="user_01",
        agent_id="agent_01",
        domain="commerce",
        action="purchase",
        resource=ResourceRef(type="computers", id="prod_01"),
        requested_at=datetime.now(UTC),
        intent=Intent(purpose="laptop procurement"),
        amount=Money(800000, "INR"),
        authorization_mode=AuthorizationMode.SUPERVISED,
    )

    initial_result = orchestrator.execute_purchase(
        action=action,
        tenant_id="tenant_01",
        variant_id="var_high",
        quantity=1,
    )
    assert initial_result.status == ActionStatus.AWAITING_APPROVAL
    assert initial_result.approval is not None
    approval_id = initial_result.approval.approval_id

    # Human manager grants approval
    approval_service = ApprovalService(approval_repo=approval_repo)
    approval_service.grant_approval(
        approval_id=approval_id,
        approver_id="manager_dave",
        tenant_id="tenant_01",
        approver_role=UserRole.ADMIN,
        caller_principal_id="manager_dave",
    )

    # Merchant drifts catalog price by 1 minor unit / paise (₹8000.01)
    drifted_variant = ProductVariant(
        variant_id="var_high",
        product_id="prod_01",
        sku="SKU-PRO-01",
        name="Pro Laptop High Tier",
        price=Money(800001, "INR"),
    )
    variant_repo.save("tenant_01", drifted_variant)

    # execute_approved_purchase MUST fail closed due to price conflict
    res = orchestrator.execute_approved_purchase(
        approval_id=approval_id,
        action=action,
        tenant_id="tenant_01",
        variant_id="var_high",
        quantity=1,
    )

    assert res.status == ActionStatus.FAILED
    assert res.decision == PolicyDecision.DENY
    assert res.conflicts is not None
    assert len(res.conflicts) > 0
    assert "Evidence conflict" in (res.rejection_reason or "")
    assert res.order is None
    assert len(payment_provider._attempts) == 0


def test_b_idem_01_execute_approved_purchase_idempotent_retry() -> None:
    """B-IDEM-01: execute_approved_purchase supports idempotent retries without ApprovalAlreadyConsumedError (§20, §42)."""
    (
        orchestrator,
        _,
        _,
        _,
        _,
        _,
        variant_repo,
        inventory_repo,
        payment_provider,
        _,
        approval_repo,
    ) = setup_orchestrator(tenant_id="tenant_01")

    # Set up high tier variant requiring approval
    variant_repo.save(
        "tenant_01",
        ProductVariant(
            variant_id="var_high",
            product_id="prod_01",
            sku="SKU-PRO-01",
            name="Pro Laptop High Tier",
            price=Money(800000, "INR"),
        ),
    )
    inventory_repo.save(
        "tenant_01",
        Inventory(
            variant_id="var_high",
            tenant_id="tenant_01",
            available=5,
            reserved=0,
        ),
    )

    action = ActionRequest(
        action_id="act_idem_app_01",
        tenant_id="tenant_01",
        principal_id="user_01",
        agent_id="agent_01",
        domain="commerce",
        action="purchase",
        resource=ResourceRef(type="computers", id="prod_01"),
        requested_at=datetime.now(UTC),
        intent=Intent(purpose="laptop procurement"),
        amount=Money(800000, "INR"),
        authorization_mode=AuthorizationMode.SUPERVISED,
    )

    initial_result = orchestrator.execute_purchase(
        action=action,
        tenant_id="tenant_01",
        variant_id="var_high",
        quantity=1,
    )
    assert initial_result.status == ActionStatus.AWAITING_APPROVAL
    assert initial_result.approval is not None
    approval_id = initial_result.approval.approval_id

    # Manager approves
    approval_service = ApprovalService(approval_repo=approval_repo)
    approval_service.grant_approval(
        approval_id=approval_id,
        approver_id="manager_dave",
        tenant_id="tenant_01",
        approver_role=UserRole.ADMIN,
        caller_principal_id="manager_dave",
    )

    # First execution succeeds
    res1 = orchestrator.execute_approved_purchase(
        approval_id=approval_id,
        action=action,
        tenant_id="tenant_01",
        variant_id="var_high",
        quantity=1,
        idempotency_key="idem_approved_retry_key",
    )
    assert res1.status == ActionStatus.COMPLETED
    assert res1.order is not None
    assert len(payment_provider._attempts) == 1

    # Retry with same idempotency key must NOT raise ApprovalAlreadyConsumedError
    res2 = orchestrator.execute_approved_purchase(
        approval_id=approval_id,
        action=action,
        tenant_id="tenant_01",
        variant_id="var_high",
        quantity=1,
        idempotency_key="idem_approved_retry_key",
    )
    assert res2.status == ActionStatus.COMPLETED
    assert res2.order is not None
    assert res2.order.order_id == res1.order.order_id
    # Payment provider was not charged twice
    assert len(payment_provider._attempts) == 1


def test_b_idem_02_idempotency_currency_conflict() -> None:
    """B-IDEM-02: Idempotency evaluation detects currency mismatch on replay (§42)."""
    (
        orchestrator,
        _,
        _,
        _,
        _,
        _,
        _,
        _,
        _,
        _,
        _,
    ) = setup_orchestrator(tenant_id="tenant_01")

    action_inr = ActionRequest(
        action_id="act_curr_01",
        tenant_id="tenant_01",
        principal_id="user_01",
        agent_id="agent_01",
        domain="commerce",
        action="purchase",
        resource=ResourceRef(type="computers", id="prod_01"),
        requested_at=datetime.now(UTC),
        intent=Intent(purpose="test currency idempotency"),
        amount=Money(129900, "INR"),
        authorization_mode=AuthorizationMode.AUTONOMOUS,
    )

    # First execution succeeds
    res = orchestrator.execute_purchase(
        action=action_inr,
        tenant_id="tenant_01",
        variant_id="var_01",
        quantity=1,
        idempotency_key="idem_curr_key_01",
    )
    assert res.status == ActionStatus.COMPLETED

    # Second execution with same minor units (129900) but currency USD must raise IdempotencyConflictError
    action_usd = ActionRequest(
        action_id="act_curr_01",
        tenant_id="tenant_01",
        principal_id="user_01",
        agent_id="agent_01",
        domain="commerce",
        action="purchase",
        resource=ResourceRef(type="computers", id="prod_01"),
        requested_at=datetime.now(UTC),
        intent=Intent(purpose="test currency idempotency"),
        amount=Money(129900, "USD"),
        authorization_mode=AuthorizationMode.AUTONOMOUS,
    )

    with pytest.raises(
        IdempotencyConflictError, match="stored currency 'INR' != incoming currency 'USD'"
    ):
        orchestrator.execute_purchase(
            action=action_usd,
            tenant_id="tenant_01",
            variant_id="var_01",
            quantity=1,
            idempotency_key="idem_curr_key_01",
        )


def test_purchase_retry_without_explicit_key_replays_one_order_and_payment() -> None:
    """The generated application key must cover retries without an HTTP key."""
    orchestrator, *_ = setup_orchestrator()
    action = ActionRequest(
        action_id="act_retry_without_key",
        tenant_id="tenant_01",
        principal_id="user_01",
        agent_id="agent_01",
        domain="commerce",
        action="purchase",
        resource=ResourceRef(type="product", id="prod_01"),
        requested_at=datetime.now(UTC),
        intent=Intent(purpose="retry default-idempotency test"),
        amount=Money(minor_units=129900, currency="INR"),
    )

    first = orchestrator.execute_purchase(action, "tenant_01", "var_01")
    second = orchestrator.execute_purchase(action, "tenant_01", "var_01")

    assert first.payment is not None
    assert second.payment is not None
    assert second.payment.attempt_id == first.payment.attempt_id
    assert first.order is not None
    assert second.order is not None
    assert second.order.order_id == first.order.order_id
    order_repo = orchestrator._order_repo
    assert order_repo is not None
    assert len(order_repo.find_all_by_payment_attempt("tenant_01", first.payment.attempt_id)) == 1


def test_retry_awaiting_approval_does_not_create_duplicate_approval() -> None:
    """A retried review response must reuse its pending approval, not fan out approvals."""
    (
        orchestrator,
        _,
        _,
        _,
        _,
        _,
        variant_repo,
        inventory_repo,
        _,
        _,
        approval_repo,
    ) = setup_orchestrator()
    variant_repo.save(
        "tenant_01",
        ProductVariant(
            variant_id="var_approval_retry",
            product_id="prod_01",
            sku="SKU-APPROVAL-RETRY",
            name="Approval retry test",
            price=Money(800000, "INR"),
        ),
    )
    inventory_repo.save(
        "tenant_01",
        Inventory(
            variant_id="var_approval_retry",
            tenant_id="tenant_01",
            available=5,
            reserved=0,
        ),
    )
    action = ActionRequest(
        action_id="act_approval_retry",
        tenant_id="tenant_01",
        principal_id="user_01",
        agent_id="agent_01",
        domain="commerce",
        action="purchase",
        resource=ResourceRef(type="computers", id="prod_01"),
        requested_at=datetime.now(UTC),
        intent=Intent(purpose="approval retry"),
        amount=Money(800000, "INR"),
        authorization_mode=AuthorizationMode.SUPERVISED,
    )

    first = orchestrator.execute_purchase(
        action, "tenant_01", "var_approval_retry", idempotency_key="idem_approval_retry"
    )
    second = orchestrator.execute_purchase(
        action, "tenant_01", "var_approval_retry", idempotency_key="idem_approval_retry"
    )

    assert first.approval is not None and second.approval is not None
    assert second.approval.approval_id == first.approval.approval_id
    pending = approval_repo.list_pending("tenant_01")
    assert [item.approval_id for item in pending].count(first.approval.approval_id) == 1


def test_conflicting_concurrent_same_key_purchase_releases_losing_inventory() -> None:
    """A changed request loses ownership before it can reserve inventory."""
    orchestrator, _, _, _, _, _, _, inventory_repo, _, _, _ = setup_orchestrator()
    barrier = Barrier(2)

    orchestrator._idempotency_store = InMemoryIdempotencyStore()

    def request(action_id: str) -> str:
        action = ActionRequest(
            action_id=action_id,
            tenant_id="tenant_01",
            principal_id="user_01",
            agent_id="agent_01",
            domain="commerce",
            action="purchase",
            resource=ResourceRef(type="product", id="prod_01"),
            requested_at=datetime.now(UTC),
            intent=Intent(purpose="concurrent conflicting-key test"),
            amount=Money(129900, "INR"),
        )
        barrier.wait(timeout=5)
        try:
            result = orchestrator.execute_purchase(
                action,
                "tenant_01",
                "var_01",
                idempotency_key="idem_shared_concurrent",
            )
        except IdempotencyConflictError:
            return "CONFLICT"
        return result.status.value

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(request, ("act_concurrent_a", "act_concurrent_b")))

    assert outcomes.count("COMPLETED") == 1
    assert outcomes.count("CONFLICT") == 1
    inventory = inventory_repo.get("tenant_01", "var_01")
    assert inventory is not None
    assert inventory.reserved == 1


def test_identical_concurrent_purchase_does_not_duplicate_inventory_or_orders() -> None:
    """Concurrent identical retries must have a single financial lifecycle."""
    orchestrator, _, _, _, _, _, _, inventory_repo, payment_provider, _, _ = setup_orchestrator()
    barrier = Barrier(2)

    orchestrator._idempotency_store = InMemoryIdempotencyStore()
    action = ActionRequest(
        action_id="act_identical_concurrent",
        tenant_id="tenant_01",
        principal_id="user_01",
        agent_id="agent_01",
        domain="commerce",
        action="purchase",
        resource=ResourceRef(type="product", id="prod_01"),
        requested_at=datetime.now(UTC),
        intent=Intent(purpose="concurrent identical retry test"),
        amount=Money(129900, "INR"),
    )

    def request() -> str:
        barrier.wait(timeout=5)
        try:
            result = orchestrator.execute_purchase(
                action,
                "tenant_01",
                "var_01",
                idempotency_key="idem_identical_concurrent",
            )
        except IdempotencyInProgressError:
            return "IN_PROGRESS"
        return result.status.value

    with patch.object(
        payment_provider, "create_payment", wraps=payment_provider.create_payment
    ) as create:
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(lambda _: request(), range(2)))
        assert create.call_count == 1
    assert outcomes.count(ActionStatus.COMPLETED.value) >= 1
    assert set(outcomes) <= {ActionStatus.COMPLETED.value, "IN_PROGRESS"}
    replay = orchestrator.execute_purchase(
        action, "tenant_01", "var_01", idempotency_key="idem_identical_concurrent"
    )
    assert replay.payment is not None
    inventory = inventory_repo.get("tenant_01", "var_01")
    assert inventory is not None
    assert inventory.reserved == 1
    assert len(payment_provider._attempts) == 1
    order_repo = orchestrator._order_repo
    assert order_repo is not None
    assert len(payment_provider._attempts) == 1
    payment_attempt_id = next(iter(payment_provider._attempts.values())).attempt_id
    assert len(order_repo.find_all_by_payment_attempt("tenant_01", payment_attempt_id)) == 1
