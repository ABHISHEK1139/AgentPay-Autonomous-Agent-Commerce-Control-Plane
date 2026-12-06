"""Requirement 3.10: a failure after an ALLOW allocation must release the daily spend.

Found in review on 2026-12-01: the POLICY_EVALUATED audit write ran after the allocation and
before the compensating ``try`` block. With the durable ledger (ADR-0019) a failing audit append
kept the spend counted for the rest of the UTC day although no payment was attempted.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from test_cart_flow import checkout_action, setup_cart_orchestrator
from test_purchase_flow import setup_orchestrator

from agentpay.domain.action_request import ActionRequest, AuthorizationMode, Intent, ResourceRef
from agentpay.domain.audit import AuditEventType
from agentpay.domain.money import Money


class _AuditUnavailableError(RuntimeError):
    pass


def _fail_policy_audit(orchestrator: object, monkeypatch: pytest.MonkeyPatch) -> None:
    original = orchestrator._audit  # type: ignore[attr-defined]

    def audit(event_type: AuditEventType, *args: object, **kwargs: object) -> None:
        if event_type is AuditEventType.POLICY_EVALUATED:
            raise _AuditUnavailableError("audit ledger unavailable")
        original(event_type, *args, **kwargs)

    monkeypatch.setattr(orchestrator, "_audit", audit)


def test_single_purchase_policy_audit_failure_releases_allocation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    orchestrator, *_ = setup_orchestrator()
    _fail_policy_audit(orchestrator, monkeypatch)
    action = ActionRequest(
        action_id="act_audit_fails",
        tenant_id="tenant_01",
        principal_id="user_01",
        agent_id="agent_01",
        domain="commerce",
        action="purchase",
        resource=ResourceRef(type="computers", id="prod_01"),
        requested_at=datetime.now(UTC),
        intent=Intent(purpose="audit failure"),
        amount=Money(129900, "INR"),
        authorization_mode=AuthorizationMode.AUTONOMOUS,
    )

    with pytest.raises(_AuditUnavailableError):
        orchestrator.execute_purchase(
            action=action, tenant_id="tenant_01", variant_id="var_01", quantity=1
        )

    assert orchestrator._get_spent_today_minor("tenant_01", "agent_01") == 0


def test_cart_checkout_policy_audit_failure_releases_allocation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    orchestrator, _, _ = setup_cart_orchestrator()
    cart = orchestrator.create_cart(
        tenant_id="tenant_01", agent_id="agent_01", principal_id="user_01"
    )
    cart = orchestrator.add_cart_item("tenant_01", cart.cart_id, "var_01", quantity=1)
    action = checkout_action(cart.cart_id, 129900, action_id="act_cart_audit_fails")
    _fail_policy_audit(orchestrator, monkeypatch)

    with pytest.raises(_AuditUnavailableError):
        orchestrator.execute_cart_purchase(
            action=action, tenant_id="tenant_01", cart_id=cart.cart_id
        )

    assert orchestrator._get_spent_today_minor("tenant_01", "agent_01") == 0
