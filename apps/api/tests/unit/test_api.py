"""Unit tests for the HTTP API layer, agent commerce routes, and emergency controls (§13, §21, §38, §67)."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from test_purchase_flow import setup_orchestrator

from agentpay.api.app import AgentPayApiApp, ApiTestClient
from agentpay.api.factory import create_app
from agentpay.config.config import AppConfig


def test_quickstart_seeded_autonomous_purchase_via_http() -> None:
    """The documented HTTP purchase works with the factory's public demo API key."""
    app = create_app(config=AppConfig())
    headers = {
        "X-API-Key": "apk_test_agent_key_tenant_01",
        "X-Tenant-ID": "tenant_01",
        "Content-Type": "application/json",
    }
    status, catalog = app.handle_request("GET", "/agent/catalog", headers)
    assert status == 200
    product = next(p for p in catalog["products"] if p["product_id"] == "prod_01")
    assert product["name"] == "Pro Laptop"
    variant = product["variants"][0]
    assert variant["variant_id"] == "var_01"
    assert variant["price_minor"] == 129900
    assert variant["currency"] == "INR"

    status, body = app.handle_request(
        "POST",
        "/api/v1/actions",
        headers,
        {
            "action_id": "act_demo_01",
            "principal_id": "user_01",
            "agent_id": "agent_01",
            "resource_id": "prod_01",
            "variant_id": "var_01",
            "amount_minor": 129900,
            "currency": "INR",
            "intent_purpose": "Hardware upgrade for CI agent",
        },
    )

    assert status == 200
    assert body["action_id"] == "act_demo_01"
    assert body["status"] == "COMPLETED"
    assert body["decision"] == "ALLOW"
    assert body["order_id"] is not None
    assert body["payment_id"] is not None
    assert body["approval_id"] is None


def test_quickstart_seeded_autonomous_purchase_via_sdk() -> None:
    """The SDK sends the documented seeded API key and tenant header."""
    from agentpay_sdk import AgentPay

    client = AgentPay(
        app=create_app(config=AppConfig()),
        tenant_id="tenant_01",
        api_key="apk_test_agent_key_tenant_01",
    )
    assert {p["product_id"] for p in client.catalog.list_products()["products"]} == {
        "prod_01",
        "prod_02",
    }

    body = client.actions.request_purchase(
        principal_id="user_01",
        agent_id="agent_01",
        product_id="prod_01",
        variant_id="var_01",
        amount_minor=129900,
        currency="INR",
        intent_purpose="Autonomous hardware requisition",
    )

    assert body["status"] == "COMPLETED"
    assert body["decision"] == "ALLOW"
    assert body["order_id"] is not None
    assert body["payment_id"] is not None
    assert body["action_id"].startswith("act_")


def test_quickstart_seeded_human_approval_flow() -> None:
    """The seeded high-value variant requires a real admin credential before execution."""
    app = create_app(config=AppConfig())
    agent_headers = {
        "X-API-Key": "apk_test_agent_key_tenant_01",
        "X-Tenant-ID": "tenant_01",
        "Content-Type": "application/json",
    }
    admin_headers = {
        "Authorization": "Bearer test_bearer_admin_token",
        "X-Tenant-ID": "tenant_01",
        "Content-Type": "application/json",
    }
    status, body = app.handle_request(
        "POST",
        "/api/v1/actions",
        agent_headers,
        {
            "action_id": "act_demo_high_value",
            "principal_id": "user_01",
            "agent_id": "agent_01",
            "resource_id": "prod_02",
            "variant_id": "var_02",
            "amount_minor": 500000,
            "currency": "INR",
            "intent_purpose": "High-value workstation purchase",
        },
    )
    assert status == 200
    assert body["action_id"] == "act_demo_high_value"
    assert body["status"] == "AWAITING_APPROVAL"
    assert body["decision"] == "REVIEW"
    assert body["order_id"] is None
    assert body["payment_id"] is None
    assert body["rejection_reason"] is None
    approval_id = body["approval_id"]
    assert isinstance(approval_id, str)
    approval_url = f"/api/v1/approvals/{approval_id}"

    status, detail = app.handle_request("GET", approval_url, admin_headers)
    assert status == 200
    assert detail["status"] == "PENDING"
    assert detail["resource_id"] == "prod_02"
    assert detail["amount_minor"] == 500000
    assert detail["currency"] == "INR"
    assert detail["principal_id"] == "user_01"
    assert detail["agent_id"] == "agent_01"

    status, granted = app.handle_request(
        "POST",
        f"{approval_url}/approve",
        admin_headers,
        {
            "approver_id": "usr_admin_01",
            "reason": "Approved high-priority hardware requisition",
        },
    )
    assert status == 200
    assert granted["status"] == "APPROVED"
    assert granted["approver_id"] == "usr_admin_01"

    execution = {"variant_id": "var_02", "idempotency_key": "idem_exec_01"}
    status, executed = app.handle_request(
        "POST", f"{approval_url}/execute", agent_headers, execution
    )
    assert status == 200
    assert executed["status"] == "COMPLETED"
    assert executed["decision"] == "ALLOW"
    assert executed["order_id"] is not None
    assert executed["payment_id"] is not None

    status, replayed = app.handle_request(
        "POST", f"{approval_url}/execute", agent_headers, execution
    )
    assert status == 200
    assert replayed["order_id"] == executed["order_id"]
    assert replayed["payment_id"] == executed["payment_id"]


def test_api_health_and_openapi() -> None:
    orch, *_ = setup_orchestrator()
    app = AgentPayApiApp(orchestrator=orch)
    client = ApiTestClient(app)

    status_code, body = client.get("/api/v1/health")
    assert status_code == 200
    assert body["status"] == "healthy"
    assert body["emergency_paused"] is False

    status_code, body = client.get("/openapi.json")
    assert status_code == 200
    assert body["openapi"] == "3.2.0"


def test_missing_tenant_header_returns_standard_error_envelope() -> None:
    orch, *_ = setup_orchestrator()
    app = AgentPayApiApp(orchestrator=orch)
    client = ApiTestClient(app).as_buyer(principal_id="user_01")

    # Calling tenant-scoped endpoint without X-Tenant-ID
    status_code, body = client.get("/agent/catalog")
    assert status_code == 400
    assert "error" in body
    assert body["error"]["code"] == "MISSING_TENANT_HEADER"
    assert "X-Tenant-ID" in body["error"]["message"]
    assert "request_id" in body["error"]


def test_agent_catalog_and_product_lookup() -> None:
    orch, *_ = setup_orchestrator()
    app = AgentPayApiApp(orchestrator=orch)
    client = ApiTestClient(app).as_buyer(principal_id="user_01")
    headers = {"x-tenant-id": "tenant_01"}

    status_code, body = client.get("/agent/catalog", headers=headers)
    assert status_code == 200
    assert len(body["products"]) == 1
    assert body["products"][0]["product_id"] == "prod_01"
    variant = body["products"][0]["variants"][0]
    assert variant["variant_id"] == "var_01"
    assert variant["price_minor"] == 129900
    assert variant["currency"] == "INR"
    assert variant["available"] == 10

    status_code, body = client.get("/agent/products/prod_01", headers=headers)
    assert status_code == 200
    assert body["name"] == "Pro Laptop"

    status_code, body = client.get("/agent/products/unknown_prod", headers=headers)
    assert status_code == 404
    assert body["error"]["code"] == "PRODUCT_NOT_FOUND"

    status_code, body = client.get("/agent/products/var_01/inventory", headers=headers)
    assert status_code == 200
    assert body["effective_available"] == 10


def test_external_agent_commerce_capability_discovery() -> None:
    orch, *_ = setup_orchestrator()
    app = AgentPayApiApp(orchestrator=orch)
    client = ApiTestClient(app)
    headers = {"x-tenant-id": "tenant_01"}

    status_code, body = client.get("/.well-known/agent-commerce")

    assert status_code == 200
    assert body["commerce"]["catalog"] == "/agent/catalog"
    assert body["commerce"]["checkout"] == "/api/v1/actions"
    assert body["authentication"]["tenant_header"] == "X-Tenant-ID"
    assert [p["name"] for p in body["protocols"]] == ["ACP", "AP2", "x402", "UAP"]

    alias_status, alias_body = client.get("/.well-known/agent-capability.json", headers=headers)
    assert alias_status == 200
    assert alias_body == body


def test_agent_catalog_query_filters_products() -> None:
    orch, *_ = setup_orchestrator()
    app = AgentPayApiApp(orchestrator=orch)
    client = ApiTestClient(app).as_buyer(principal_id="user_01")

    status_code, body = client.get(
        "/agent/catalog?q=laptop",
        headers={"x-tenant-id": "tenant_01"},
    )

    assert status_code == 200
    assert [product["product_id"] for product in body["products"]] == ["prod_01"]


def test_action_execution_autonomous_allow() -> None:
    orch, *_ = setup_orchestrator()
    app = AgentPayApiApp(orchestrator=orch)
    client = ApiTestClient(app).as_buyer(principal_id="user_01")
    headers = {"x-tenant-id": "tenant_01"}

    payload = {
        "action_id": "api_act_01",
        "principal_id": "user_01",
        "agent_id": "agent_01",
        "resource_id": "prod_01",
        "variant_id": "var_01",
        "amount_minor": 129900,
        "currency": "INR",
        "intent_purpose": "API purchase test",
    }

    status_code, body = client.post("/api/v1/actions", json_body=payload, headers=headers)
    assert status_code == 200
    assert body["status"] == "COMPLETED"
    assert body["decision"] == "ALLOW"
    assert body["order_id"] is not None
    assert body["payment_id"] is not None


def test_emergency_kill_switch_lifecycle() -> None:
    orch, *_ = setup_orchestrator()
    app = AgentPayApiApp(orchestrator=orch)
    client = ApiTestClient(app).as_buyer(principal_id="user_01")
    admin_client = client.as_admin(principal_id="sec_operator")
    headers = {"x-tenant-id": "tenant_01"}

    # 1. Trigger kill switch pause via admin credentials (§21, §67)
    status_code, body = admin_client.post(
        "/api/v1/emergency/pause",
        json_body={"operator_id": "sec_operator", "reason": "Suspected breach"},
        headers=headers,
    )
    assert status_code == 200
    assert body["status"] == "PAUSED"
    assert app.get_emergency_status()["paused"] is True

    # 2. Subsequent autonomous action is blocked immediately (503)
    payload = {
        "action_id": "api_act_blocked",
        "principal_id": "user_01",
        "agent_id": "agent_01",
        "resource_id": "prod_01",
        "variant_id": "var_01",
        "amount_minor": 129900,
        "currency": "INR",
    }
    status_code, body = client.post("/api/v1/actions", json_body=payload, headers=headers)
    assert status_code == 503
    assert body["error"]["code"] == "EMERGENCY_PAUSE_ACTIVE"

    # 3. Resume operations via admin credentials
    status_code, body = admin_client.post(
        "/api/v1/emergency/resume",
        json_body={"operator_id": "sec_operator"},
        headers=headers,
    )
    assert status_code == 200
    assert body["status"] == "ACTIVE"
    assert app.get_emergency_status()["paused"] is False

    # 4. Action succeeds now
    status_code, body = client.post("/api/v1/actions", json_body=payload, headers=headers)
    assert status_code == 200
    assert body["status"] == "COMPLETED"


def test_approval_flow_via_http() -> None:
    orch, *_, variant_repo, inv_repo, _, _, _approval_repo = setup_orchestrator()
    app = AgentPayApiApp(orchestrator=orch)
    client = ApiTestClient(app).as_admin()
    headers = {"x-tenant-id": "tenant_01"}

    from agentpay.domain.commerce import Inventory, ProductVariant
    from agentpay.domain.money import Money

    variant_repo.save(
        "tenant_01",
        ProductVariant(
            variant_id="var_expensive",
            product_id="prod_01",
            sku="SKU-EXPENSIVE",
            name="Max Server",
            price=Money(800000, "INR"),
        ),
    )
    inv_repo.save(
        "tenant_01",
        Inventory(
            variant_id="var_expensive",
            tenant_id="tenant_01",
            available=5,
            reserved=0,
        ),
    )

    # 1. Action exceeds autonomous limit -> REVIEW -> AWAITING_APPROVAL
    payload = {
        "action_id": "api_act_review",
        "principal_id": "user_01",
        "agent_id": "agent_01",
        "resource_id": "prod_01",
        "variant_id": "var_expensive",
        "amount_minor": 800000,
        "currency": "INR",
        "intent_purpose": "expensive purchase",
    }
    status_code, body = client.post("/api/v1/actions", json_body=payload, headers=headers)
    assert status_code == 200
    assert body["status"] == "AWAITING_APPROVAL"
    assert body["decision"] == "REVIEW"
    approval_id = body["approval_id"]
    assert approval_id is not None

    # 2. Grant approval via HTTP
    status_code, body = client.post(
        f"/api/v1/approvals/{approval_id}/approve",
        json_body={"approver_id": "usr_test_admin"},
        headers=headers,
    )
    assert status_code == 200
    assert body["status"] == "APPROVED"
    assert body["approver_id"] == "usr_test_admin"

    # 3. GET /api/v1/approvals/{approval_id} exposes all 9 binding fields (§20, §66)
    status_code, detail = client.get(
        f"/api/v1/approvals/{approval_id}",
        headers=headers,
    )
    assert status_code == 200
    assert detail["approval_id"] == approval_id
    assert detail["tenant_id"] == "tenant_01"
    assert detail["principal_id"] == "user_01"
    assert detail["agent_id"] == "agent_01"
    assert detail["action_id"] == "api_act_review"
    assert detail["status"] == "APPROVED"
    assert detail["amount_minor"] == 800000
    assert detail["currency"] == "INR"
    assert detail["intent_purpose"] == "expensive purchase"
    assert detail["approver_id"] == "usr_test_admin"

    # 4. Cross-principal execution attempt is rejected (§20)
    status_code, err_resp = client.post(
        f"/api/v1/approvals/{approval_id}/execute",
        json_body={
            "action_id": "api_act_review",
            "principal_id": "user_imposter",
            "agent_id": "agent_01",
            "variant_id": "var_expensive",
            "amount_minor": 800000,
            "currency": "INR",
        },
        headers=headers,
    )
    assert status_code == 422
    assert "Principal mismatch" in err_resp["error"]["message"]

    # 5. Legitimate principal execution succeeds (§20)
    status_code, exec_resp = client.post(
        f"/api/v1/approvals/{approval_id}/execute",
        json_body={
            "action_id": "api_act_review",
            "principal_id": "user_01",
            "agent_id": "agent_01",
            "variant_id": "var_expensive",
            "amount_minor": 800000,
            "currency": "INR",
        },
        headers=headers,
    )
    assert status_code == 200
    assert exec_resp["status"] == "COMPLETED"


def test_api_expired_approval_decisions_and_execution_return_409() -> None:
    orch, *_, variant_repo, inv_repo, _, _, approval_repo = setup_orchestrator()
    app = AgentPayApiApp(orchestrator=orch)
    client = ApiTestClient(app).as_admin()
    headers = {"x-tenant-id": "tenant_01"}

    from agentpay.domain.commerce import Inventory, ProductVariant
    from agentpay.domain.money import Money

    variant_repo.save(
        "tenant_01",
        ProductVariant(
            variant_id="var_expiry",
            product_id="prod_01",
            sku="SKU-EXPIRY",
            name="Expiry Server",
            price=Money(800000, "INR"),
        ),
    )
    inv_repo.save(
        "tenant_01",
        Inventory(variant_id="var_expiry", tenant_id="tenant_01", available=5, reserved=0),
    )

    payload = {
        "principal_id": "user_01",
        "agent_id": "agent_01",
        "resource_id": "prod_01",
        "variant_id": "var_expiry",
        "amount_minor": 800000,
        "currency": "INR",
        "intent_purpose": "expiry test",
    }
    status, body = client.post(
        "/api/v1/actions", json_body={**payload, "action_id": "act_expiry_1"}, headers=headers
    )
    assert status == 200
    approval_id = body["approval_id"]
    approval = approval_repo.get("tenant_01", approval_id)
    assert approval is not None
    approval_repo.save(
        "tenant_01",
        replace(approval, expires_at=datetime.now(UTC) - timedelta(seconds=1)),
    )
    status, body = client.post(
        f"/api/v1/approvals/{approval_id}/approve",
        json_body={"approver_id": "usr_test_admin"},
        headers=headers,
    )
    assert status == 409
    assert body["error"]["code"] == "APPROVAL_EXPIRED"


def test_expired_approval_submitted_to_actions_returns_409() -> None:
    """Approved purchases submitted through /actions preserve the expiry status contract."""
    orch, *_, variant_repo, inv_repo, _, _, approval_repo = setup_orchestrator()
    app = AgentPayApiApp(orchestrator=orch)
    client = ApiTestClient(app).as_admin()
    headers = {"x-tenant-id": "tenant_01"}

    from agentpay.domain.commerce import Inventory, ProductVariant
    from agentpay.domain.money import Money

    variant_repo.save(
        "tenant_01",
        ProductVariant(
            "var_expiry_action", "prod_01", "SKU-EXP-ACTION", "Expiry", Money(800000, "INR")
        ),
    )
    inv_repo.save("tenant_01", Inventory("var_expiry_action", "tenant_01", available=5, reserved=0))
    payload = {
        "action_id": "act_expiry_action_route",
        "principal_id": "user_01",
        "agent_id": "agent_01",
        "resource_id": "prod_01",
        "variant_id": "var_expiry_action",
        "amount_minor": 800000,
        "currency": "INR",
        "intent_purpose": "expiry action route",
    }
    status, body = client.post("/api/v1/actions", json_body=payload, headers=headers)
    assert status == 200 and body["status"] == "AWAITING_APPROVAL"
    approval_id = body["approval_id"]
    status, _ = client.post(
        f"/api/v1/approvals/{approval_id}/approve",
        json_body={"approver_id": "usr_test_admin"},
        headers=headers,
    )
    assert status == 200
    approval = approval_repo.get("tenant_01", approval_id)
    assert approval is not None
    approval_repo.save(
        "tenant_01",
        replace(approval, execution_expires_at=datetime.now(UTC) - timedelta(seconds=1)),
    )

    status, body = client.post(
        "/api/v1/actions",
        json_body={**payload, "approval_id": approval_id},
        headers=headers,
    )

    assert status == 409
    assert body["error"]["code"] == "APPROVAL_EXPIRED"
    inventory = inv_repo.get("tenant_01", "var_expiry_action")
    assert inventory is not None and inventory.reserved == 0
    from agentpay.adapters.mock.mock_payment_provider import MockPaymentProvider

    assert isinstance(orch._payment_provider, MockPaymentProvider)
    assert orch._payment_provider._attempts == {}

    status, body = client.post(
        "/api/v1/actions", json_body={**payload, "action_id": "act_expiry_2"}, headers=headers
    )
    assert status == 200
    approval_id = body["approval_id"]
    status, _ = client.post(
        f"/api/v1/approvals/{approval_id}/approve",
        json_body={"approver_id": "usr_test_admin"},
        headers=headers,
    )
    assert status == 200
    approval = approval_repo.get("tenant_01", approval_id)
    assert approval is not None
    approval_repo.save(
        "tenant_01",
        replace(approval, execution_expires_at=datetime.now(UTC) - timedelta(seconds=1)),
    )
    status, body = client.post(
        f"/api/v1/approvals/{approval_id}/execute",
        json_body={**payload, "action_id": "act_expiry_2"},
        headers=headers,
    )
    assert status == 409
    assert body["error"]["code"] == "APPROVAL_EXPIRED"


def test_emergency_endpoints_accessible_without_tenant_header() -> None:
    """Verify operator can query status, pause, and resume without X-Tenant-ID header (§21, §67)."""
    orch, *_ = setup_orchestrator()
    app = AgentPayApiApp(orchestrator=orch)
    client = ApiTestClient(app).as_admin(principal_id="secops_01")

    # 1. Query status without tenant header
    status, body = client.get("/api/v1/emergency/status", headers={"x-operator-id": "secops_01"})
    assert status == 200
    assert body["paused"] is False
    assert body["emergency_paused"] is False

    # 2. Pause without tenant header
    status, body = client.post(
        "/api/v1/emergency/pause",
        json_body={"operator_id": "secops_01", "reason": "Sev 1 triage"},
        headers={"x-operator-id": "secops_01"},
    )
    assert status == 200
    assert body["status"] == "PAUSED"
    assert body["paused"] is True
    assert body["emergency_paused"] is True
    assert app.is_emergency_paused is True

    # 3. Resume without tenant header
    status, body = client.post(
        "/api/v1/emergency/resume",
        json_body={"operator_id": "secops_01"},
        headers={"x-operator-id": "secops_01"},
    )
    assert status == 200
    assert body["status"] == "ACTIVE"
    assert body["paused"] is False
    assert body["emergency_paused"] is False
    assert app.is_emergency_paused is False


def test_verify_audit_chain_script_cli_execution(tmp_path: Any) -> None:
    """Verify scripts/verify_audit_chain.py CLI returns 0 on valid export and 1 on tamper."""
    import json
    import subprocess

    from agentpay.adapters.in_memory.audit_ledger import InMemoryAuditLedger
    from agentpay.domain.audit import AuditEventType

    ledger = InMemoryAuditLedger()
    e1 = ledger.record_event(
        event_type=AuditEventType.ACTION_REQUESTED,
        action_id="act_01",
        tenant_id="tenant_01",
        actor="user_01",
        data={"amount": 100},
        agent_id="agent_01",
    )
    e2 = ledger.record_event(
        event_type=AuditEventType.POLICY_EVALUATED,
        action_id="act_01",
        tenant_id="tenant_01",
        actor="policy_engine",
        data={"decision": "ALLOW"},
        agent_id="agent_01",
    )

    valid_file = tmp_path / "valid_audit.jsonl"
    lines = [
        json.dumps(
            {
                "event_id": e.event_id,
                "tenant_id": e.tenant_id,
                "actor": e.actor,
                "event_type": e.event_type.value,
                "timestamp": e.timestamp.isoformat(),
                "data": e.data,
                "previous_event_hash": e.previous_event_hash,
                "event_hash": e.event_hash,
                "agent_id": e.agent_id,
                "action_id": e.action_id,
            }
        )
        for e in [e1, e2]
    ]
    valid_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

    # Valid run
    res_valid = subprocess.run(
        ["uv", "run", "python", "scripts/verify_audit_chain.py", str(valid_file)],
        capture_output=True,
        text=True,
    )
    assert res_valid.returncode == 0
    assert "SUCCESS" in res_valid.stdout

    # Tampered run
    tampered_file = tmp_path / "tampered_audit.jsonl"
    lines_tampered = list(lines)
    record = json.loads(lines_tampered[0])
    record["data"] = {"amount": 999999}  # Tamper payload
    lines_tampered[0] = json.dumps(record)
    tampered_file.write_text("\n".join(lines_tampered) + "\n", encoding="utf-8")

    res_tampered = subprocess.run(
        ["uv", "run", "python", "scripts/verify_audit_chain.py", str(tampered_file)],
        capture_output=True,
        text=True,
    )
    assert res_tampered.returncode == 1
    assert "FAILED" in res_tampered.stderr


def test_error_envelope_includes_trace_id_correlation() -> None:
    """Error envelopes must contain trace_id for forensic correlation (§13, §47)."""
    orch, *_ = setup_orchestrator()
    app = AgentPayApiApp(orchestrator=orch)
    client = ApiTestClient(app)

    # 1. Custom trace ID propagated into error response
    status, body = client.get(
        "/agent/catalog",
        headers={"x-trace-id": "trace_custom_12345"},
        auth=False,
    )
    assert status == 401
    assert "error" in body
    assert body["error"]["trace_id"] == "trace_custom_12345"
    assert "request_id" in body["error"]

    # 2. Auto-generated trace ID when none is provided
    status2, body2 = client.get("/agent/catalog", auth=False)
    assert status2 == 401
    assert "error" in body2
    assert body2["error"]["trace_id"] is not None
    assert body2["error"]["trace_id"].startswith("trace_")


def test_b_api_01_non_dict_json_body_returns_422() -> None:
    """B-API-01: Non-dict JSON bodies to mutating endpoints return 422 INVALID_REQUEST_BODY, never 500 (§13)."""
    orch, *_ = setup_orchestrator()
    app = AgentPayApiApp(orchestrator=orch)
    admin_client = ApiTestClient(app).as_admin()
    buyer_client = ApiTestClient(app).as_buyer(principal_id="user_01")
    headers = {"x-tenant-id": "tenant_01"}

    # 1. List body to emergency pause
    status, body = admin_client.post(
        "/api/v1/emergency/pause", json_body=[1, 2, 3], headers=headers
    )
    assert status == 422
    assert body["error"]["code"] == "INVALID_REQUEST_BODY"

    # 2. String body to actions endpoint
    status, body = buyer_client.post(
        "/api/v1/actions", json_body="unexpected_string", headers=headers
    )
    assert status == 422
    assert body["error"]["code"] == "INVALID_REQUEST_BODY"

    # 3. List body to tool execution
    status, body = buyer_client.post(
        "/agent/tools/catalog_search/execute",
        json_body=[{"tool": "catalog_search"}],
        headers=headers,
    )
    assert status == 422
    assert body["error"]["code"] == "INVALID_REQUEST_BODY"

    # 4. Integer body to token revocation
    status, body = admin_client.post("/api/v1/auth/tokens/revoke", json_body=12345, headers=headers)
    assert status == 422
    assert body["error"]["code"] == "INVALID_REQUEST_BODY"

    # 5. Non-dict to webhook returns 400 (consistent with webhook payload validation)
    status, body = buyer_client.post(
        "/api/v1/webhooks/payments", json_body=[1, 2, 3], headers=headers, auth=False
    )
    assert status == 400
    assert body["error"]["code"] == "INVALID_PAYLOAD"


def test_b_api_02_execute_approved_purchase_via_api() -> None:
    """B-API-02: Approved purchases can be executed via POST /api/v1/approvals/{id}/execute or approval_id in action submission (§20)."""
    orch, *_, variant_repo, inv_repo, _, _, _ = setup_orchestrator()
    app = AgentPayApiApp(orchestrator=orch)
    client = ApiTestClient(app).as_admin()
    headers = {"x-tenant-id": "tenant_01"}

    from agentpay.domain.commerce import Inventory, ProductVariant
    from agentpay.domain.money import Money

    variant_repo.save(
        "tenant_01",
        ProductVariant(
            variant_id="var_expensive_api",
            product_id="prod_01",
            sku="SKU-EXPENSIVE-API",
            name="Max Server API",
            price=Money(800000, "INR"),
        ),
    )
    inv_repo.save(
        "tenant_01",
        Inventory(
            variant_id="var_expensive_api",
            tenant_id="tenant_01",
            available=5,
            reserved=0,
        ),
    )

    # 1. Submit purchase requiring approval
    payload = {
        "action_id": "act_api_exec_01",
        "principal_id": "user_01",
        "agent_id": "agent_01",
        "resource_id": "prod_01",
        "variant_id": "var_expensive_api",
        "amount_minor": 800000,
        "currency": "INR",
        "intent_purpose": "expensive server",
    }
    status, body = client.post("/api/v1/actions", json_body=payload, headers=headers)
    assert status == 200
    assert body["status"] == "AWAITING_APPROVAL"
    approval_id = body["approval_id"]
    assert approval_id is not None

    # 2. Grant approval
    status, body = client.post(
        f"/api/v1/approvals/{approval_id}/approve",
        json_body={"approver_id": "usr_test_admin"},
        headers=headers,
    )
    assert status == 200
    assert body["status"] == "APPROVED"

    # 3. Execute approved purchase via POST /api/v1/approvals/{id}/execute
    exec_payload = {
        "action_id": "act_api_exec_01",
        "principal_id": "user_01",
        "agent_id": "agent_01",
        "variant_id": "var_expensive_api",
        "resource_id": "prod_01",
        "amount_minor": 800000,
        "currency": "INR",
        "quantity": 1,
    }
    status, body = client.post(
        f"/api/v1/approvals/{approval_id}/execute",
        json_body=exec_payload,
        headers=headers,
    )
    assert status == 200
    assert body["status"] == "COMPLETED"
    assert body["decision"] == "ALLOW"
    assert body["order_id"] is not None
    assert body["payment_id"] is not None

    # 4. An exact retry replays the completed result without creating a second payment.
    status, body = client.post(
        f"/api/v1/approvals/{approval_id}/execute",
        json_body=exec_payload,
        headers=headers,
    )
    assert status == 200
    assert body["status"] == "COMPLETED"
    assert body["order_id"] is not None
    assert body["payment_id"] is not None
    from agentpay.adapters.mock.mock_payment_provider import MockPaymentProvider

    assert isinstance(orch._payment_provider, MockPaymentProvider)
    assert len(orch._payment_provider._attempts) == 1

    # 5. Also verify execution via POST /api/v1/actions with approval_id parameter
    payload2 = {
        "action_id": "act_api_exec_02",
        "principal_id": "user_01",
        "agent_id": "agent_01",
        "resource_id": "prod_01",
        "variant_id": "var_expensive_api",
        "amount_minor": 800000,
        "currency": "INR",
        "intent_purpose": "second expensive server",
    }
    status, body = client.post("/api/v1/actions", json_body=payload2, headers=headers)
    assert status == 200
    approval_id_2 = body["approval_id"]
    assert approval_id_2 is not None

    client.post(
        f"/api/v1/approvals/{approval_id_2}/approve",
        json_body={"approver_id": "usr_test_admin"},
        headers=headers,
    )

    payload2["approval_id"] = approval_id_2
    status, body = client.post("/api/v1/actions", json_body=payload2, headers=headers)
    assert status == 200
    assert body["status"] == "COMPLETED"
    assert body["decision"] == "ALLOW"
    assert body["order_id"] is not None


def test_approved_action_submission_restores_and_checks_intent_purpose() -> None:
    orch, *_, variant_repo, inv_repo, _, _, _ = setup_orchestrator()
    app = AgentPayApiApp(orchestrator=orch)
    client = ApiTestClient(app).as_admin()
    headers = {"x-tenant-id": "tenant_01"}

    from agentpay.domain.commerce import Inventory, ProductVariant
    from agentpay.domain.money import Money

    variant_repo.save(
        "tenant_01",
        ProductVariant(
            variant_id="var_intent_context_api",
            product_id="prod_01",
            sku="SKU-INTENT-CONTEXT",
            name="Intent Context Server",
            price=Money(800000, "INR"),
        ),
    )
    inv_repo.save(
        "tenant_01",
        Inventory(
            variant_id="var_intent_context_api",
            tenant_id="tenant_01",
            available=5,
            reserved=0,
        ),
    )
    payload = {
        "action_id": "act_intent_context_api",
        "principal_id": "user_01",
        "agent_id": "agent_01",
        "resource_id": "prod_01",
        "variant_id": "var_intent_context_api",
        "amount_minor": 800000,
        "currency": "INR",
        "intent_purpose": "Purchase a build server for CI",
    }
    status, body = client.post("/api/v1/actions", json_body=payload, headers=headers)
    assert status == 200
    assert body["status"] == "AWAITING_APPROVAL"
    approval_id = body["approval_id"]
    assert isinstance(approval_id, str)

    status, _ = client.post(
        f"/api/v1/approvals/{approval_id}/approve",
        json_body={"approver_id": "usr_test_admin"},
        headers=headers,
    )
    assert status == 200

    execution = {**payload, "approval_id": approval_id}
    execution.pop("intent_purpose")
    status, body = client.post("/api/v1/actions", json_body=execution, headers=headers)
    assert status == 200
    assert body["status"] == "COMPLETED"
    assert body["payment_id"] is not None

    conflicting = {**execution, "intent_purpose": "Different purchase intent"}
    status, body = client.post("/api/v1/actions", json_body=conflicting, headers=headers)
    assert status == 422
    assert body["error"]["code"] == "APPROVAL_BINDING_MISMATCH"

    changed_variant = {**execution, "variant_id": "var_01"}
    status, body = client.post("/api/v1/actions", json_body=changed_variant, headers=headers)
    assert status == 409
    assert body["error"]["code"] == "IDEMPOTENCY_CONFLICT"

    changed_quantity = {**execution, "quantity": 2}
    status, body = client.post("/api/v1/actions", json_body=changed_quantity, headers=headers)
    assert status == 409
    assert body["error"]["code"] == "IDEMPOTENCY_CONFLICT"

    from agentpay.adapters.mock.mock_payment_provider import MockPaymentProvider

    assert isinstance(orch._payment_provider, MockPaymentProvider)
    assert len(orch._payment_provider._attempts) == 1


@pytest.mark.parametrize("intent_purpose", ["", "  ", 7, True, [], {}])
def test_action_rejects_invalid_intent_purpose_without_execution(intent_purpose: Any) -> None:
    orch, *_ = setup_orchestrator()
    app = AgentPayApiApp(orchestrator=orch)
    client = ApiTestClient(app).as_admin()
    status, body = client.post(
        "/api/v1/actions",
        json_body={
            "action_id": "act_invalid_intent_purpose",
            "principal_id": "user_01",
            "agent_id": "agent_01",
            "resource_id": "prod_01",
            "variant_id": "var_01",
            "amount_minor": 129900,
            "currency": "INR",
            "intent_purpose": intent_purpose,
        },
        headers={"x-tenant-id": "tenant_01"},
    )

    assert status == 422
    assert body["error"]["code"] == "INVALID_INTENT_PURPOSE"
    from agentpay.adapters.mock.mock_payment_provider import MockPaymentProvider

    assert isinstance(orch._payment_provider, MockPaymentProvider)
    assert orch._payment_provider._attempts == {}


@pytest.mark.parametrize("approval_id", ["", "  ", 7, True, [], {}])
def test_action_rejects_invalid_approval_id_without_execution(approval_id: Any) -> None:
    orch, *_ = setup_orchestrator()
    app = AgentPayApiApp(orchestrator=orch)
    client = ApiTestClient(app).as_admin()
    status, body = client.post(
        "/api/v1/actions",
        json_body={
            "action_id": "act_invalid_approval_id",
            "principal_id": "user_01",
            "agent_id": "agent_01",
            "resource_id": "prod_01",
            "variant_id": "var_01",
            "amount_minor": 129900,
            "currency": "INR",
            "approval_id": approval_id,
        },
        headers={"x-tenant-id": "tenant_01"},
    )

    assert status == 422
    assert body["error"]["code"] == "INVALID_APPROVAL_ID"
    from agentpay.adapters.mock.mock_payment_provider import MockPaymentProvider

    assert isinstance(orch._payment_provider, MockPaymentProvider)
    assert orch._payment_provider._attempts == {}


def test_api_bug_fixes_and_robustness() -> None:
    """Verify bug fixes for route normalization, input validation, and domain error handling."""
    orch, *_ = setup_orchestrator()
    app = AgentPayApiApp(orchestrator=orch)
    client = ApiTestClient(app)
    headers = {"x-tenant-id": "tenant_01"}

    # Bug 3: URL normalization with query strings and trailing slashes on unauthenticated routes
    status, body = client.get("/api/v1/health?check=1")
    assert status == 200
    assert body["status"] == "healthy"

    status, body = client.get("/api/v1/health/")
    assert status == 200
    assert body["status"] == "healthy"

    status, body = client.get("/.well-known/agent-commerce/")
    assert status == 200
    assert "commerce" in body

    # Bug 4: Empty product ID path returns 404 without crashing with IndexError
    buyer_client = ApiTestClient(app).as_buyer(principal_id="user_01")
    status, body = buyer_client.get("/agent/products/", headers=headers)
    assert status == 404
    assert "error" in body

    # Bug 5: Float and boolean amounts / quantities are strictly rejected
    base_payload = {
        "action_id": "act_type_chk_01",
        "principal_id": "user_01",
        "agent_id": "agent_01",
        "resource_id": "prod_01",
        "variant_id": "var_01",
        "amount_minor": 1299.50,  # float amount
        "currency": "INR",
        "intent_purpose": "type check test",
    }
    status, body = buyer_client.post("/api/v1/actions", json_body=base_payload, headers=headers)
    assert status == 422
    assert body["error"]["code"] == "INVALID_AMOUNT"

    base_payload["amount_minor"] = True  # bool amount
    status, body = buyer_client.post("/api/v1/actions", json_body=base_payload, headers=headers)
    assert status == 422
    assert body["error"]["code"] == "INVALID_AMOUNT"

    base_payload["amount_minor"] = -500  # negative amount
    status, body = buyer_client.post("/api/v1/actions", json_body=base_payload, headers=headers)
    assert status == 422
    assert body["error"]["code"] == "INVALID_AMOUNT"

    base_payload["amount_minor"] = 129900
    base_payload["quantity"] = 2.5  # float quantity
    status, body = buyer_client.post("/api/v1/actions", json_body=base_payload, headers=headers)
    assert status == 422
    assert body["error"]["code"] == "INVALID_QUANTITY"

    base_payload["quantity"] = True  # bool quantity
    status, body = buyer_client.post("/api/v1/actions", json_body=base_payload, headers=headers)
    assert status == 422
    assert body["error"]["code"] == "INVALID_QUANTITY"

    base_payload["quantity"] = 0  # non-positive quantity
    status, body = buyer_client.post("/api/v1/actions", json_body=base_payload, headers=headers)
    assert status == 422
    assert body["error"]["code"] == "INVALID_QUANTITY"

    # Bug 6: Invalid currency handled cleanly as 400 instead of 500 INTERNAL_ERROR
    base_payload["quantity"] = 1
    base_payload["currency"] = "INVALID_CURR"
    status, body = buyer_client.post("/api/v1/actions", json_body=base_payload, headers=headers)
    assert status == 400
    assert body["error"]["code"] == "INVALID_CURRENCY"

    # Bug 1 & 2: Rate limiting covers execute and approval inspection
    tight_app = AgentPayApiApp(
        orchestrator=orch,
        mutating_agent_capacity=1,
        mutating_agent_refill_rate=0.01,
        read_agent_capacity=1,
        read_agent_refill_rate=0.01,
    )
    assert tight_app._is_mutating_route("/api/v1/approvals/appr_123/execute", "POST") is True
    assert tight_app._is_read_route("/api/v1/approvals/appr_123", "GET") is True
