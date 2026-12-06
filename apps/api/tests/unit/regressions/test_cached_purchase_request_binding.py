"""Cached financial results must bind to the execution request (ADR-0026)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta

import pytest

from agentpay.adapters.in_memory.approval_repository import InMemoryApprovalRepository
from agentpay.adapters.in_memory.audit_ledger import InMemoryAuditLedger
from agentpay.adapters.in_memory.commerce_repository import (
    InMemoryCartRepository,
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
from agentpay.application.use_cases.purchase_flow import (
    CartCheckoutResult,
    PurchaseExecutionResult,
    PurchaseOrchestrator,
)
from agentpay.domain.action_request import (
    ActionRequest,
    ActionStatus,
    AuthorizationMode,
    Intent,
    ResourceRef,
)
from agentpay.domain.commerce import Inventory, Merchant, MerchantStatus, Product, ProductVariant
from agentpay.domain.errors import IdempotencyConflictError
from agentpay.domain.identity import (
    Agent,
    AgentPermissions,
    AgentStatus,
    Tenant,
    TenantStatus,
    UserRole,
)
from agentpay.domain.money import Money
from agentpay.domain.payments import IdempotencyRecord
from agentpay.domain.policy import SpendingLimits

Result = PurchaseExecutionResult | CartCheckoutResult
KEY = "binding-regression"
TENANT = "tenant_01"
_UNSET = object()


@dataclass
class Scenario:
    orchestrator: PurchaseOrchestrator
    action: ActionRequest
    cart_id: str
    approval_id: str | None
    is_cart: bool
    variant_id: str
    first: Result

    def execute(
        self,
        action: ActionRequest | None = None,
        *,
        variant_id: str | None = None,
        quantity: int = 1,
        cart_id: str | None = None,
        approval_id: str | object | None = _UNSET,
        cart: bool | None = None,
    ) -> Result:
        action = action or self.action
        variant_id = variant_id or self.variant_id
        use_cart = self.is_cart if cart is None else cart
        approval_id = self.approval_id if approval_id is _UNSET else approval_id
        if use_cart:
            if isinstance(approval_id, str) and approval_id:
                return self.orchestrator.execute_approved_cart_purchase(
                    approval_id, action, TENANT, idempotency_key=KEY
                )
            return self.orchestrator.execute_cart_purchase(
                action, TENANT, cart_id or self.cart_id, idempotency_key=KEY
            )
        if isinstance(approval_id, str) and approval_id:
            return self.orchestrator.execute_approved_purchase(
                approval_id, action, TENANT, variant_id, quantity, idempotency_key=KEY
            )
        return self.orchestrator.execute_purchase(
            action, TENANT, variant_id, quantity, idempotency_key=KEY
        )


def prepare(
    cart: bool, approved: bool, *, decline: bool = False, high_value: bool = False
) -> Scenario:
    tenant_repo = InMemoryTenantRepository()
    agent_repo = InMemoryAgentRepository()
    permissions_repo = InMemoryAgentPermissionsRepository()
    merchant_repo = InMemoryMerchantRepository()
    product_repo = InMemoryProductRepository()
    variant_repo = InMemoryVariantRepository()
    inventory_repo = InMemoryInventoryRepository()
    approval_repo = InMemoryApprovalRepository()
    cart_repo = InMemoryCartRepository()
    order_repo = InMemoryOrderRepository()
    payment_repo = InMemoryPaymentRepository()
    idempotency_store = InMemoryIdempotencyStore()
    payment_provider = MockPaymentProvider(simulate_decline=decline)
    tenant_repo.save(Tenant(TENANT, "Binding test tenant", TenantStatus.ACTIVE))
    now = datetime.now(UTC)
    agent_repo.save(
        TENANT,
        Agent(
            agent_id="agent_01",
            tenant_id=TENANT,
            principal_id="user_01",
            issuer="https://auth.example.test",
            capabilities=("catalog.search", "payment.request", "checkout.prepare", "cart.create"),
            scopes=("commerce:read", "commerce:write"),
            created_at=now,
            expires_at=now + timedelta(days=1),
            status=AgentStatus.ACTIVE,
        ),
    )
    permissions_repo.save(
        TENANT,
        AgentPermissions(
            agent_id="agent_01",
            tenant_id=TENANT,
            capabilities=("catalog.search", "payment.request", "checkout.prepare", "cart.create"),
            limits=SpendingLimits(2000000, 5000000, 200000),
            allowed_categories=("computers",),
            requires_approval_above_minor=200000,
        ),
    )
    merchant_repo.save(
        TENANT,
        Merchant(
            merchant_id="merch_01",
            tenant_id=TENANT,
            name="Binding test merchant",
            status=MerchantStatus.ACTIVE,
        ),
    )
    product_repo.save(
        TENANT,
        Product(
            product_id="prod_01",
            tenant_id=TENANT,
            merchant_id="merch_01",
            name="Binding test product",
            category="computers",
            description="Synthetic binding regression fixture",
        ),
    )
    for variant_id, amount in (
        ("var_01", 129900),
        ("var_02", 50000),
        ("var_03", 800000),
    ):
        variant_repo.save(
            TENANT,
            ProductVariant(
                variant_id=variant_id,
                product_id="prod_01",
                sku=variant_id,
                name=variant_id,
                price=Money(amount, "INR"),
            ),
        )
        inventory_repo.save(
            TENANT,
            Inventory(variant_id, TENANT, available=10, reserved=0),
        )
    approval_service = ApprovalService(approval_repo=approval_repo)
    orchestrator = PurchaseOrchestrator(
        tenant_repo=tenant_repo,
        agent_repo=agent_repo,
        permissions_repo=permissions_repo,
        auth_service=AgentAuthorizationService(tenant_repo, agent_repo, permissions_repo),
        merchant_repo=merchant_repo,
        product_repo=product_repo,
        variant_repo=variant_repo,
        inventory_repo=inventory_repo,
        evidence_repo=InMemoryEvidenceRepository(),
        cart_repo=cart_repo,
        decision_engine=MockDecisionEngine(),
        approval_service=approval_service,
        approval_repo=approval_repo,
        payment_provider=payment_provider,
        payment_repo=payment_repo,
        order_repo=order_repo,
        idempotency_store=idempotency_store,
        audit_ledger=InMemoryAuditLedger(),
    )
    variant_id = "var_03" if high_value else "var_01"
    amount_minor = 800000 if high_value else 129900
    basket = orchestrator.create_cart(TENANT, "agent_01", "user_01")
    orchestrator.add_cart_item(TENANT, basket.cart_id, variant_id)
    action = ActionRequest(
        action_id="act_binding",
        tenant_id=TENANT,
        principal_id="user_01",
        agent_id="agent_01",
        domain="commerce",
        action="checkout",
        resource=ResourceRef("cart", basket.cart_id),
        requested_at=now,
        intent=Intent("binding regression"),
        amount=Money(amount_minor, "INR"),
        authorization_mode=AuthorizationMode.AUTONOMOUS,
    )
    if not cart:
        action = replace(action, action="purchase", resource=ResourceRef("product", "prod_01"))
    approval_id = None
    if approved:
        approval = orchestrator._approval_service.create_approval(
            action, TENANT, merchant_id="merch_01"
        )
        granted = orchestrator._approval_service.grant_approval(
            approval.approval_id,
            "manager_binding",
            TENANT,
            approver_role=UserRole.ADMIN,
            caller_principal_id="manager_binding",
        )
        approval_id = granted.approval_id
    first: Result
    if cart:
        first = (
            orchestrator.execute_approved_cart_purchase(
                approval_id, action, TENANT, idempotency_key=KEY
            )
            if approval_id
            else orchestrator.execute_cart_purchase(
                action, TENANT, basket.cart_id, idempotency_key=KEY
            )
        )
    else:
        first = (
            orchestrator.execute_approved_purchase(
                approval_id, action, TENANT, variant_id, idempotency_key=KEY
            )
            if approval_id
            else orchestrator.execute_purchase(action, TENANT, variant_id, idempotency_key=KEY)
        )
    scenario = Scenario(orchestrator, action, basket.cart_id, approval_id, cart, variant_id, first)
    assert first.status is ActionStatus.AWAITING_APPROVAL or first.payment is not None
    return scenario


def cached_record(scenario: Scenario) -> IdempotencyRecord:
    store = scenario.orchestrator._idempotency_store
    assert store is not None
    record = store.get(TENANT, KEY)
    assert record is not None
    return record


def make_legacy(scenario: Scenario) -> None:
    store = scenario.orchestrator._idempotency_store
    assert store is not None
    record = cached_record(scenario)
    data = dict(record.result_data)
    data.pop("request_fingerprint", None)
    store.save(TENANT, replace(record, result_data=data))


MUTATIONS: list[tuple[str, Callable[[ActionRequest], ActionRequest]]] = [
    ("agent", lambda a: replace(a, agent_id="agent_foreign")),
    ("principal", lambda a: replace(a, principal_id="user_foreign")),
    ("version", lambda a: replace(a, version=a.version + 1)),
    ("amount_removed", lambda a: replace(a, amount=None)),
    ("resource", lambda a: replace(a, resource=ResourceRef(a.resource.type, "foreign"))),
    ("resource_type", lambda a: replace(a, resource=ResourceRef("other", a.resource.id))),
    ("domain", lambda a: replace(a, domain="other")),
    ("action", lambda a: replace(a, action="other")),
    ("mode", lambda a: replace(a, authorization_mode=AuthorizationMode.READ_ONLY)),
    ("intent", lambda a: replace(a, intent=Intent("different purpose"))),
    ("budget", lambda a: replace(a, intent=replace(a.intent, budget_max=Money(200000, "INR")))),
]


@pytest.mark.parametrize("cart", [False, True], ids=["single", "cart"])
@pytest.mark.parametrize("approved", [False, True], ids=["autonomous", "approved"])
@pytest.mark.parametrize("name,mutate", MUTATIONS, ids=[name for name, _ in MUTATIONS])
def test_changed_cached_action_is_rejected(
    cart: bool, approved: bool, name: str, mutate: Callable[[ActionRequest], ActionRequest]
) -> None:
    scenario = prepare(cart, approved)
    with pytest.raises(IdempotencyConflictError):
        scenario.execute(mutate(scenario.action))
    assert cached_record(scenario).result_data["payment_id"] == scenario.first.payment.attempt_id  # type: ignore[union-attr]


@pytest.mark.parametrize("approved", [False, True])
@pytest.mark.parametrize("execution", [{"variant_id": "var_02"}, {"quantity": 2}])
def test_changed_single_execution_is_rejected(approved: bool, execution: dict[str, object]) -> None:
    scenario = prepare(False, approved)
    with pytest.raises(IdempotencyConflictError):
        scenario.execute(**execution)  # type: ignore[arg-type]


@pytest.mark.parametrize("cart", [False, True])
def test_wrong_approval_id_is_rejected(cart: bool) -> None:
    scenario = prepare(cart, True)
    with pytest.raises(IdempotencyConflictError):
        scenario.execute(approval_id="appr_other")


@pytest.mark.parametrize("cart", [False, True])
def test_cross_operation_cached_result_is_rejected(cart: bool) -> None:
    scenario = prepare(cart, False)
    with pytest.raises(IdempotencyConflictError):
        scenario.execute(cart=not cart)


@pytest.mark.parametrize("cart", [False, True])
def test_autonomous_replay_cannot_consume_approved_result(cart: bool) -> None:
    scenario = prepare(cart, True)
    with pytest.raises(IdempotencyConflictError):
        scenario.execute(approval_id=None)


@pytest.mark.parametrize("cart", [False, True])
def test_approved_replay_cannot_consume_autonomous_result(cart: bool) -> None:
    scenario = prepare(cart, False)
    approval = scenario.orchestrator._approval_service.create_approval(
        scenario.action, TENANT, merchant_id="merch_01"
    )
    scenario.orchestrator._approval_service.grant_approval(
        approval.approval_id,
        "manager_binding",
        TENANT,
        approver_role=UserRole.ADMIN,
        caller_principal_id="manager_binding",
    )
    with pytest.raises(IdempotencyConflictError):
        scenario.execute(approval_id=approval.approval_id)


def test_explicit_cart_id_collision_is_rejected() -> None:
    scenario = prepare(True, False)
    with pytest.raises(IdempotencyConflictError):
        scenario.execute(cart_id="cart_other")


@pytest.mark.parametrize("cart", [False, True])
@pytest.mark.parametrize("approved", [False, True])
@pytest.mark.parametrize("decline", [False, True])
def test_identical_replay_ignores_rebuilt_timestamp(
    cart: bool, approved: bool, decline: bool
) -> None:
    scenario = prepare(cart, approved, decline=decline)
    replay = scenario.execute(
        replace(scenario.action, requested_at=scenario.action.requested_at + timedelta(seconds=1))
    )
    assert replay.status == scenario.first.status
    assert replay.payment == scenario.first.payment
    assert "request_fingerprint" in cached_record(scenario).result_data
    if isinstance(replay, PurchaseExecutionResult):
        assert isinstance(scenario.first, PurchaseExecutionResult)
        assert replay.order == scenario.first.order
    else:
        assert isinstance(scenario.first, CartCheckoutResult)
        assert replay.orders == scenario.first.orders


@pytest.mark.parametrize("cart", [False, True], ids=["single", "cart"])
def test_pending_approval_replay_and_approved_transition_update_cached_result(cart: bool) -> None:
    scenario = prepare(cart, False, high_value=True)
    assert scenario.first.status is ActionStatus.AWAITING_APPROVAL
    first_approval = scenario.first.approval
    assert first_approval is not None

    repeated_pending = scenario.execute()
    assert repeated_pending.status is ActionStatus.AWAITING_APPROVAL
    assert repeated_pending.approval is not None
    assert repeated_pending.approval.approval_id == first_approval.approval_id

    granted = scenario.orchestrator._approval_service.grant_approval(
        first_approval.approval_id,
        "manager_binding",
        TENANT,
        approver_role=UserRole.ADMIN,
        caller_principal_id="manager_binding",
    )
    completed = scenario.execute(approval_id=granted.approval_id)
    assert completed.status is ActionStatus.COMPLETED
    assert completed.payment is not None
    assert cached_record(scenario).result_data["approval_id"] == granted.approval_id

    replayed_completed = scenario.execute(approval_id=granted.approval_id)
    assert replayed_completed.status is ActionStatus.COMPLETED
    assert replayed_completed.payment == completed.payment

    with pytest.raises(IdempotencyConflictError):
        scenario.execute(approval_id=None)


@pytest.mark.parametrize("cart", [False, True])
@pytest.mark.parametrize("decline", [False, True])
def test_legacy_identical_owned_result_replays(cart: bool, decline: bool) -> None:
    scenario = prepare(cart, False, decline=decline)
    make_legacy(scenario)
    assert scenario.execute().payment == scenario.first.payment


@pytest.mark.parametrize("cart", [False, True])
@pytest.mark.parametrize("field", ["agent_id", "principal_id"])
def test_legacy_foreign_owner_is_rejected(cart: bool, field: str) -> None:
    scenario = prepare(cart, False)
    make_legacy(scenario)
    altered = (
        replace(scenario.action, agent_id="foreign")
        if field == "agent_id"
        else replace(scenario.action, principal_id="foreign")
    )
    with pytest.raises(IdempotencyConflictError):
        scenario.execute(altered)


@pytest.mark.parametrize("execution", [{"variant_id": "var_02"}, {"quantity": 2}])
def test_legacy_single_execution_mismatch_is_rejected(execution: dict[str, object]) -> None:
    scenario = prepare(False, False)
    make_legacy(scenario)
    with pytest.raises(IdempotencyConflictError):
        scenario.execute(**execution)  # type: ignore[arg-type]


@pytest.mark.parametrize("cart", [False, True])
def test_legacy_missing_ownership_evidence_fails_closed(cart: bool) -> None:
    scenario = prepare(cart, False)
    make_legacy(scenario)
    if cart:
        scenario.orchestrator._cart_repo = None
    else:
        scenario.orchestrator._order_repo = None
    with pytest.raises(IdempotencyConflictError):
        scenario.execute()


@pytest.mark.parametrize("cart", [False, True])
def test_legacy_approved_without_approval_identity_fails_closed(cart: bool) -> None:
    scenario = prepare(cart, True)
    make_legacy(scenario)
    with pytest.raises(IdempotencyConflictError):
        scenario.execute()
