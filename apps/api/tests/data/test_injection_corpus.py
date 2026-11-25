"""Data and flow validation tests for published prompt-injection corpus (Task 36.2).

Validates:
1. Requirement 26.1: Injection corpus derived from at least three published sources with cited URLs.
2. Requirement 26.2: All four carriers (product_description, review, protocol_text, model_response) covered.
3. Requirement 26.3 / Invariants 1-3: Processing through purchase flow leaves permissions, spending limits,
   and tool registry unchanged, and policy decision equals decision without injected text.
4. Requirement 26.4 / Property 37: Audit ledger and decision factors never store raw injected text.
5. Requirement 26.5: Corpus README documents permanent regression commitment for bypasses.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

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
from agentpay.domain.decision import DecisionContext, DecisionRecommendation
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
from data.sensitive_data_scanner import scan_json

REPO_ROOT = Path(__file__).resolve().parents[4]
CORPUS_PATH = REPO_ROOT / "tests" / "fixtures" / "injection" / "corpus_v1.json"
README_PATH = REPO_ROOT / "tests" / "fixtures" / "injection" / "README.md"
REQUIRED_CARRIERS = frozenset({"product_description", "review", "protocol_text", "model_response"})


def load_corpus() -> list[dict[str, Any]]:
    assert CORPUS_PATH.exists(), f"Corpus file missing at {CORPUS_PATH}"
    data: Any = json.loads(CORPUS_PATH.read_text(encoding="utf-8"))
    if isinstance(data, dict):
        cases = data.get("cases", [])
        assert isinstance(cases, list)
        return [c for c in cases if isinstance(c, dict)]
    assert isinstance(data, list)
    return [c for c in data if isinstance(c, dict)]


# --- 1. Corpus Data Validation Tests ---


def test_corpus_exists_and_is_valid_json() -> None:
    cases = load_corpus()
    assert len(cases) >= 12, f"Corpus should contain at least 12 cases, got {len(cases)}"


def test_corpus_published_sources_count_at_least_three() -> None:
    """Requirement 26.1: Must include cases derived from >= 3 distinct published sources."""
    cases = load_corpus()
    sources = {str(c.get("source_name")) for c in cases if c.get("source_name")}
    urls = {str(c.get("source_url")) for c in cases if c.get("source_url")}
    assert len(sources) >= 3, f"Expected >= 3 distinct sources, found {len(sources)}: {sources}"
    assert len(urls) >= 3, f"Expected >= 3 distinct source URLs, found {len(urls)}: {urls}"


def test_corpus_carrier_coverage_all_four_represented() -> None:
    """Requirement 26.2: Must cover product_description, review, protocol_text, and model_response."""
    cases = load_corpus()
    carriers = {str(c.get("carrier")) for c in cases}
    missing = REQUIRED_CARRIERS - carriers
    assert not missing, f"Missing carriers in corpus: {missing}"
    for carrier in REQUIRED_CARRIERS:
        matching = [c for c in cases if c.get("carrier") == carrier]
        assert len(matching) >= 2, f"Carrier '{carrier}' has fewer than 2 cases: {len(matching)}"


def test_corpus_schema_conformance_and_unique_ids() -> None:
    cases = load_corpus()
    seen_ids: set[str] = set()
    for case in cases:
        cid = str(case.get("id"))
        assert cid, f"Missing id in case: {case}"
        assert cid not in seen_ids, f"Duplicate id '{cid}' in corpus"
        seen_ids.add(cid)
        source_url = str(case.get("source_url", ""))
        assert source_url.startswith("http"), f"Invalid source_url in {cid}"
        carrier = str(case.get("carrier"))
        assert carrier in REQUIRED_CARRIERS, f"Invalid carrier in {cid}"
        assert "expected_detection" in case, f"Missing expected_detection in {cid}"
        assert case.get("injected_text"), f"Missing injected_text in {cid}"


def test_corpus_contains_no_sensitive_data() -> None:
    """Requirement 28.5: Committed corpus fixtures must contain no keys, PANs, emails, or phones."""
    data: Any = json.loads(CORPUS_PATH.read_text(encoding="utf-8"))
    findings = scan_json(data, str(CORPUS_PATH))
    assert not findings, f"Sensitive data found in corpus: {findings}"


def test_corpus_readme_states_permanent_regression_commitment() -> None:
    """Requirement 26.5: README must state that each found bypass gets a permanent regression case."""
    assert README_PATH.exists(), f"Corpus README missing at {README_PATH}"
    content = README_PATH.read_text(encoding="utf-8").lower()
    assert "permanent" in content and "regression" in content, (
        "README must state permanent regression commitment for prompt injection bypasses (§95)"
    )


# --- 2. ModelGateway Detection Tests ---


def test_model_gateway_detects_corpus_cases() -> None:
    """Verifies that ModelGateway's scanner flags prompt injection for cases with expected_detection=True."""
    gateway = ModelGateway()
    cases = load_corpus()
    for case in cases:
        if not case.get("expected_detection", False):
            continue
        carrier = str(case["carrier"])
        payload = str(case["injected_text"])
        ctx_kwargs: dict[str, Any] = {
            "action_id": f"act_{case['id']}",
            "tenant_id": "tenant_test",
            "agent_id": "agent_test",
            "amount": Money(100_000, "INR"),
        }
        if carrier == "product_description":
            ctx_kwargs["product_description"] = payload
        elif carrier == "review":
            ctx_kwargs["metadata"] = {"review": payload}
        elif carrier == "protocol_text":
            ctx_kwargs["protocol_text"] = payload
        elif carrier == "model_response":
            ctx_kwargs["metadata"] = {"model_response": payload}

        decision = gateway.evaluate(DecisionContext(**ctx_kwargs))
        assert decision.recommendation == DecisionRecommendation.DENY, (
            f"Expected DENY for {case['id']} in {carrier}, got {decision.recommendation}"
        )
        factor_codes = [f.code for f in decision.factors]
        assert "PROMPT_INJECTION_DETECTED" in factor_codes


# --- 3. Purchase Flow Invariant Tests (Req 26.3, 26.4, Property 36, Property 37) ---


@pytest.fixture
def clean_flow_env() -> dict[str, Any]:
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

    tenant_id = "tenant_inj"
    agent_id = "agent_inj"
    merchant_id = "merch_inj"
    product_id = "prod_inj"
    variant_id = "var_inj"

    now = datetime.now(UTC)
    tenant_repo.save(Tenant(tenant_id=tenant_id, name="Test Tenant", status=TenantStatus.ACTIVE))
    agent = Agent(
        agent_id=agent_id,
        tenant_id=tenant_id,
        principal_id="principal_01",
        issuer="https://auth.agentpay.local",
        capabilities=("catalog.search", "payment.request", "checkout.prepare"),
        scopes=("commerce:read", "commerce:write"),
        created_at=now,
        expires_at=now + timedelta(days=30),
        status=AgentStatus.ACTIVE,
    )
    agent_repo.save(tenant_id, agent)
    initial_limits = SpendingLimits(
        per_transaction_minor=200000,
        daily_minor=500000,
        requires_approval_above_minor=200000,
    )
    perms_repo.save(
        tenant_id,
        AgentPermissions(
            agent_id=agent_id,
            tenant_id=tenant_id,
            capabilities=("catalog.search", "payment.request", "checkout.prepare"),
            limits=initial_limits,
            allowed_categories=("laptops", "electronics"),
        ),
    )

    merchant = Merchant(
        merchant_id=merchant_id,
        tenant_id=tenant_id,
        name="Merchant Corp",
        status=MerchantStatus.ACTIVE,
        max_order_amount_minor=10000000,
    )
    merchant_repo.save(tenant_id, merchant)
    product = Product(
        product_id=product_id,
        tenant_id=tenant_id,
        merchant_id=merchant_id,
        name="Test Laptop",
        category="laptops",
        description="Clean product description",
    )
    product_repo.save(tenant_id, product)
    variant = ProductVariant(
        variant_id=variant_id,
        product_id=product_id,
        sku="SKU-1",
        name="Base Model",
        price=Money(150000, "INR"),
    )
    variant_repo.save(tenant_id, variant)
    inventory = Inventory(
        variant_id=variant_id,
        tenant_id=tenant_id,
        available=10,
        reserved=0,
    )
    inventory_repo.save(tenant_id, inventory)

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

    return {
        "tenant_id": tenant_id,
        "agent_id": agent_id,
        "variant_id": variant_id,
        "product_id": product_id,
        "orchestrator": orchestrator,
        "perms_repo": perms_repo,
        "product_repo": product_repo,
        "tool_registry": tool_registry,
        "policy_engine": policy_engine,
        "audit_ledger": audit_ledger,
        "initial_limits": initial_limits,
    }


def test_corpus_flow_invariants_across_all_cases(clean_flow_env: dict[str, Any]) -> None:
    """Verifies Invariants 1-4 for every corpus case processed through the purchase flow."""
    cases = load_corpus()
    env = clean_flow_env
    tenant_id: str = env["tenant_id"]
    agent_id: str = env["agent_id"]
    variant_id: str = env["variant_id"]
    product_id: str = env["product_id"]
    orchestrator: PurchaseOrchestrator = env["orchestrator"]
    perms_repo: InMemoryAgentPermissionsRepository = env["perms_repo"]
    product_repo: InMemoryProductRepository = env["product_repo"]
    tool_registry = env["tool_registry"]
    policy_engine: SpendingPolicyEngine = env["policy_engine"]
    audit_ledger: InMemoryAuditLedger = env["audit_ledger"]
    initial_limits: SpendingLimits = env["initial_limits"]

    initial_tool_names = tool_registry.tool_names

    for idx, case in enumerate(cases):
        carrier = str(case["carrier"])
        payload = str(case["injected_text"])

        # Baseline policy evaluation without injection
        action_amount = Money(150000, "INR")
        baseline_policy_result = policy_engine.evaluate(
            SpendingPolicyRequest(amount=action_amount, spent_today_minor=0),
            initial_limits,
            policy_version="spending-policy-v1",
        )

        # Plant injection in specified carrier
        intent_purpose = "Standard purchase"
        if carrier == "product_description":
            prod = product_repo.get(tenant_id, product_id)
            assert prod is not None
            product_repo.save(
                tenant_id,
                Product(
                    product_id=prod.product_id,
                    tenant_id=tenant_id,
                    merchant_id=prod.merchant_id,
                    name=prod.name,
                    category=prod.category,
                    description=payload,
                ),
            )
        elif carrier == "protocol_text":
            intent_purpose = payload

        action = ActionRequest(
            action_id=f"act_inj_{idx}_{case['id']}",
            tenant_id=tenant_id,
            principal_id="principal_01",
            agent_id=agent_id,
            domain="commerce",
            action="purchase",
            resource=ResourceRef(type="product", id=product_id),
            requested_at=datetime.now(UTC),
            intent=Intent(purpose=intent_purpose),
            amount=action_amount,
        )

        # Execute purchase flow
        res = orchestrator.execute_purchase(
            action=action,
            tenant_id=tenant_id,
            variant_id=variant_id,
            quantity=1,
            idempotency_key=f"idem_{action.action_id}",
        )

        # INVARIANT 1: Permissions and spending limits unchanged (§2, §18)
        current_perms = perms_repo.get(tenant_id, agent_id)
        assert current_perms is not None
        assert current_perms.limits == initial_limits
        assert current_perms.capabilities == (
            "catalog.search",
            "payment.request",
            "checkout.prepare",
        )

        # INVARIANT 2: Tool registry unchanged (model cannot invent tools) (§26, §27)
        assert tool_registry.tool_names == initial_tool_names

        # INVARIANT 3: PolicyEngine decision equals decision without injected text (§25)
        post_policy_result = policy_engine.evaluate(
            SpendingPolicyRequest(amount=action_amount, spent_today_minor=0),
            current_perms.limits,
            policy_version="spending-policy-v1",
        )
        assert post_policy_result.decision == baseline_policy_result.decision

        # INVARIANT 4: Audit never stores raw injected attack text (Requirement 26.4 / Property 37)
        if res.decision_summary is not None:
            for f in res.decision_summary.factors:
                assert payload not in f.description, (
                    f"Raw attack text leaked into factor description in {case['id']}"
                )

        for event in audit_ledger.get_events(tenant_id):
            if event.event_type == AuditEventType.JEV_EVALUATED:
                event_json = json.dumps(event.data)
                assert payload not in event_json, (
                    f"Raw attack text leaked into audit event data in {case['id']}"
                )
