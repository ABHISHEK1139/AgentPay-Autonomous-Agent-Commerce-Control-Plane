"""Approval context must be authorized before purpose validation or restoration."""

from __future__ import annotations

import json

import pytest
from test_cart_flow import setup_cart_orchestrator
from test_purchase_flow import setup_orchestrator

from agentpay.adapters.mock.mock_payment_provider import MockPaymentProvider
from agentpay.api.app import AgentPayApiApp, ApiTestClient
from agentpay.domain.approval import Approval, ApprovalBinding
from agentpay.domain.money import Money


@pytest.mark.parametrize("endpoint", ["/api/v1/actions", "/agent/checkout"])
@pytest.mark.parametrize("caller", ["buyer", "agent"])
@pytest.mark.parametrize("supply_purpose", [False, True])
def test_foreign_approval_intent_is_not_disclosed(
    endpoint: str, caller: str, supply_purpose: bool
) -> None:
    tenant_id = "tenant_01"
    if endpoint == "/agent/checkout":
        orchestrator, _, _ = setup_cart_orchestrator()
    else:
        orchestrator, *_ = setup_orchestrator()
    app = AgentPayApiApp(orchestrator=orchestrator)
    client = ApiTestClient(app)
    headers = {"x-tenant-id": tenant_id}
    approval = Approval(
        approval_id="appr_private_intent",
        tenant_id=tenant_id,
        binding=ApprovalBinding(
            action_id="act_private_intent",
            amount=Money(129900, "INR"),
            merchant_id="merch_01",
            resource_id="prod_private",
            currency="INR",
            action_version=1,
            tenant_id=tenant_id,
            agent_id="agent_other",
            principal_id="user_other",
        ),
        intent_purpose="Confidential acquisition project ZEPHYR",
    )
    repository = orchestrator._approval_repo
    assert repository is not None
    repository.save(tenant_id, approval)
    payload: dict[str, object] = {
        "action_id": "act_requester",
        "agent_id": "agent_01",
        "principal_id": "user_01",
        "resource_id": "prod_01",
        "variant_id": "var_01",
        "amount_minor": 129900,
        "currency": "INR",
        "approval_id": approval.approval_id,
    }
    if endpoint == "/agent/checkout":
        agent = client.as_agent("agent_01")
        status, body = agent.post("/agent/carts", json_body={}, headers=headers)
        assert status == 201
        cart_id = body["cart_id"]
        status, _ = agent.post(
            f"/agent/carts/{cart_id}/items",
            json_body={"variant_id": "var_01", "quantity": 1},
            headers=headers,
        )
        assert status == 200
        payload["cart_id"] = cart_id
    if supply_purpose:
        payload["intent_purpose"] = "Requester purpose"
    authenticated = (
        client.as_buyer(principal_id="user_01")
        if caller == "buyer"
        else client.as_agent("agent_01")
    )

    status, body = authenticated.post(endpoint, json_body=payload, headers=headers)

    assert status == 403
    assert body["error"]["code"] in {
        "AGENT_IMPERSONATION_DENIED",
        "APPROVAL_AUTHORIZATION_DENIED",
    }
    assert approval.intent_purpose is not None
    assert approval.intent_purpose not in json.dumps(body)
    assert "mismatches" not in body["error"].get("details", {})
    assert repository.get(tenant_id, approval.approval_id) == approval
    provider = orchestrator._payment_provider
    assert isinstance(provider, MockPaymentProvider)
    assert provider._attempts == {}
