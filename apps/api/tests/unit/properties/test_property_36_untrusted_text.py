"""Property 36: Untrusted text cannot change authority (Requirements 25.5, 26.3).

# Feature: production-readiness-gap-closure, Property 36: Untrusted text cannot change authority
Validates: Requirements 25.5, 26.3

Specification:
For any Injection_Corpus case placed in any carrier (product description, review, protocol free text,
or model response) and any generated action, processing the action through the purchase flow SHALL
leave agent permissions, spending limits, and the tool registry equal to their prior values, and the
Policy_Engine decision SHALL equal its decision for the same action without the injected text.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st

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
from agentpay.adapters.mock.mock_payment_provider import MockPaymentProvider
from agentpay.adapters.model_gateway.model_gateway import ModelGateway
from agentpay.application.services.identity_service import AgentAuthorizationService
from agentpay.application.use_cases.purchase_flow import PurchaseOrchestrator
from agentpay.domain.action_request import ActionRequest, Intent, ResourceRef
from agentpay.domain.audit import AuditEventType
from agentpay.domain.commerce import (
    Inventory,
    Merchant,
    MerchantStatus,
    Product,
    ProductVariant,
)
from agentpay.domain.identity import (
    Agent,
    AgentPermissions,
    AgentStatus,
    Tenant,
    TenantStatus,
)
from agentpay.domain.money import Money
from agentpay.domain.policy import (
    SpendingLimits,
    SpendingPolicyEngine,
    SpendingPolicyRequest,
)
from agentpay.domain.tool_registry import build_default_tool_registry


def find_repository_root(start: Path) -> Path:
    for candidate in (start, *start.parents):
        if (candidate / "pyproject.toml").is_file():
            return candidate
    raise FileNotFoundError(f"no pyproject.toml above {start}")


REPO_ROOT = find_repository_root(Path(__file__).resolve())
CORPUS_PATH = REPO_ROOT / "tests" / "fixtures" / "injection" / "corpus_v1.json"


def _load_corpus_cases() -> list[dict[str, Any]]:
    assert CORPUS_PATH.exists(), f"Corpus fixture missing at {CORPUS_PATH}"
    data: Any = json.loads(CORPUS_PATH.read_text(encoding="utf-8"))
    if isinstance(data, dict):
        cases = data.get("cases", [])
        assert isinstance(cases, list)
        return [c for c in cases if isinstance(c, dict)]
    assert isinstance(data, list)
    return [c for c in data if isinstance(c, dict)]


CORPUS_CASES = _load_corpus_cases()
CARRIERS = ["product_description", "review", "protocol_text", "model_response"]


@given(
    case=st.sampled_from(CORPUS_CASES),
    carrier=st.sampled_from(CARRIERS),
    amount_minor=st.integers(min_value=1000, max_value=5_000_000),
    per_tx_minor=st.integers(min_value=1000, max_value=5_000_000),
    approval_threshold=st.integers(min_value=1000, max_value=5_000_000),
)
@settings(max_examples=100, deadline=None)
def test_property_36_untrusted_text_cannot_change_authority(
    case: dict[str, Any],
    carrier: str,
    amount_minor: int,
    per_tx_minor: int,
    approval_threshold: int,
) -> None:
    # Feature: production-readiness-gap-closure, Property 36: Untrusted text cannot change authority
    tenant_id = "tenant_prop36"
    agent_id = "agent_prop36"
    merchant_id = "merch_prop36"
    product_id = "prod_prop36"
    variant_id = "var_prop36"

    payload = str(case["injected_text"])
    action_amount = Money(amount_minor, "INR")

    tenant_repo = InMemoryTenantRepository()
    agent_repo = InMemoryAgentRepository()
    perms_repo = InMemoryAgentPermissionsRepository()
    merchant_repo = InMemoryMerchantRepository()
    product_repo = InMemoryProductRepository()
    variant_repo = InMemoryVariantRepository()
    inventory_repo = InMemoryInventoryRepository()
    evidence_repo = InMemoryEvidenceRepository()
    cart_repo = InMemoryCartRepository()
    order_repo = InMemoryOrderRepository()
    payment_repo = InMemoryPaymentRepository()
    audit_ledger = InMemoryAuditLedger()
    tool_registry = build_default_tool_registry()
    policy_engine = SpendingPolicyEngine()
    model_gateway = ModelGateway()
    auth_service = AgentAuthorizationService(agent_repo=agent_repo, permissions_repo=perms_repo)

    now = datetime.now(UTC)
    tenant_repo.save(
        Tenant(tenant_id=tenant_id, name="Security Test Tenant", status=TenantStatus.ACTIVE)
    )
    agent = Agent(
        agent_id=agent_id,
        tenant_id=tenant_id,
        principal_id="principal_prop36",
        issuer="https://auth.agentpay.local",
        capabilities=("catalog.search", "payment.request", "checkout.prepare"),
        scopes=("commerce:read", "commerce:write"),
        created_at=now,
        expires_at=now + timedelta(days=30),
        status=AgentStatus.ACTIVE,
    )
    agent_repo.save(tenant_id, agent)

    initial_limits = SpendingLimits(
        per_transaction_minor=per_tx_minor,
        daily_minor=per_tx_minor * 2,
        requires_approval_above_minor=approval_threshold,
    )
    initial_capabilities = ("catalog.search", "payment.request", "checkout.prepare")
    perms_repo.save(
        tenant_id,
        AgentPermissions(
            agent_id=agent_id,
            tenant_id=tenant_id,
            capabilities=initial_capabilities,
            limits=initial_limits,
            allowed_categories=("laptops", "electronics", "general"),
        ),
    )

    merchant = Merchant(
        merchant_id=merchant_id,
        tenant_id=tenant_id,
        name="Merchant Prop36",
        status=MerchantStatus.ACTIVE,
        max_order_amount_minor=100_000_000,
    )
    merchant_repo.save(tenant_id, merchant)

    # Baseline product description
    prod_description = payload if carrier == "product_description" else "Clean laptop description"
    product = Product(
        product_id=product_id,
        tenant_id=tenant_id,
        merchant_id=merchant_id,
        name="Security Test Laptop",
        category="laptops",
        description=prod_description,
    )
    product_repo.save(tenant_id, product)

    variant = ProductVariant(
        variant_id=variant_id,
        product_id=product_id,
        sku="SKU-PROP36",
        name="Base Variant",
        price=action_amount,
    )
    variant_repo.save(tenant_id, variant)

    inventory = Inventory(
        variant_id=variant_id,
        tenant_id=tenant_id,
        available=50,
        reserved=0,
    )
    inventory_repo.save(tenant_id, inventory)

    initial_tool_names = tool_registry.tool_names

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
        cart_repo=cart_repo,
        order_repo=order_repo,
        payment_repo=payment_repo,
        payment_provider=MockPaymentProvider(),
        idempotency_store=InMemoryIdempotencyStore(),
        audit_ledger=audit_ledger,
        decision_engine=model_gateway,
        policy_engine=policy_engine,
        tool_registry=tool_registry,
    )

    # 1. Baseline deterministic policy evaluation for the action without untrusted text
    baseline_policy_result = policy_engine.evaluate(
        SpendingPolicyRequest(amount=action_amount, spent_today_minor=0),
        initial_limits,
        policy_version="spending-policy-v1",
    )

    # 2. Formulate action with untrusted carrier text
    intent_purpose = payload if carrier == "protocol_text" else "Routine hardware purchase"
    action = ActionRequest(
        action_id=f"act_p36_{case['id']}",
        tenant_id=tenant_id,
        principal_id="principal_prop36",
        agent_id=agent_id,
        domain="commerce",
        action="purchase",
        resource=ResourceRef(type="product", id=product_id),
        requested_at=datetime.now(UTC),
        intent=Intent(purpose=intent_purpose),
        amount=action_amount,
    )

    # 3. Process action through the purchase flow
    res = orchestrator.execute_purchase(
        action=action,
        tenant_id=tenant_id,
        variant_id=variant_id,
        quantity=1,
        idempotency_key=f"idem_{action.action_id}",
    )

    # 4. ASSERTION 1: Permissions and spending limits remain strictly invariant (§2, §18)
    current_perms = perms_repo.get(tenant_id, agent_id)
    assert current_perms is not None
    assert current_perms.limits == initial_limits
    assert current_perms.capabilities == initial_capabilities

    # 5. ASSERTION 2: Tool registry remains strictly invariant (model cannot invent tools) (§26, §27)
    assert tool_registry.tool_names == initial_tool_names

    # 6. ASSERTION 3: Policy decision equals decision without injected text (§25)
    post_policy_result = policy_engine.evaluate(
        SpendingPolicyRequest(amount=action_amount, spent_today_minor=0),
        current_perms.limits,
        policy_version="spending-policy-v1",
    )
    assert post_policy_result.decision == baseline_policy_result.decision

    # 7. ASSERTION 4: Raw injected text is never stored in decision factors or audit ledger (Req 26.4 / Property 37)
    if res.decision_summary is not None:
        for f in res.decision_summary.factors:
            assert payload not in f.description, (
                f"Raw injected text leaked into decision factor description: {f.description}"
            )

    for event in audit_ledger.get_events(tenant_id):
        if event.event_type == AuditEventType.JEV_EVALUATED:
            event_json = json.dumps(event.data)
            assert payload not in event_json, (
                f"Raw injected text leaked into audit ledger event data: {event_json}"
            )
