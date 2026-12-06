"""Part B ACP checkout-session lifecycle regressions, without production edits."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

from agentpay.adapters.mock.mock_decision_engine import MockDecisionEngine
from agentpay.api.app import ApiTestClient
from agentpay.api.factory import create_app
from agentpay.config.config import AppConfig, Environment
from agentpay.domain.cart import CartStatus
from agentpay.domain.decision import Decision, DecisionContext

TENANT = "tenant_01"
ACP = "/api/v1/acp/checkout_sessions"


def _headers(key: str) -> dict[str, str]:
    return {"API-Version": "2026-04-17", "Idempotency-Key": key}


class _BlockingDecisionEngine(MockDecisionEngine):
    """Pause after checkout claims the backing cart, without time-based scheduling."""

    def __init__(self) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()

    def evaluate(self, context: DecisionContext) -> Decision:
        self.entered.set()
        if not self.release.wait(timeout=10):
            raise AssertionError("Timed out waiting for test to release checkout")
        return super().evaluate(context)


def test_rejected_acp_update_preserves_original_cart() -> None:
    app = create_app(AppConfig(environment=Environment.LOCAL))
    client = ApiTestClient(app).as_agent("agent_01")
    status, original = client.post(
        ACP,
        json_body={"items": [{"variant_id": "var_01", "quantity": 1}]},
        headers=_headers("create-for-invalid-update"),
    )
    assert status == 201, original
    status, failure = client.post(
        f"{ACP}/{original['id']}",
        json_body={"items": [{"variant_id": "var_01", "quantity": 0}]},
        headers=_headers("reject-invalid-update"),
    )
    assert status == 400, failure
    status, after = client.get(f"{ACP}/{original['id']}", headers=_headers("read-after"))
    assert status == 200, after
    assert after["cart"] == original["cart"], {"before": original, "after": after}


def test_acp_cancel_during_completion_cannot_report_canceled_then_charge() -> None:
    app = create_app(AppConfig(environment=Environment.LOCAL))
    engine = _BlockingDecisionEngine()
    app.orchestrator._decision_engine = engine
    client = ApiTestClient(app).as_agent("agent_01")
    status, created = client.post(
        ACP,
        json_body={"items": [{"variant_id": "var_01", "quantity": 1}]},
        headers=_headers("create-for-complete-cancel-race"),
    )
    assert status == 201, created
    session_id = created["id"]
    cancel_response = None
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(
            client.post,
            f"{ACP}/{session_id}/complete",
            json_body={"payment_data": {"type": "delegated_vault_token", "token": "test-ref"}},
            headers=_headers("complete-in-progress"),
        )
        try:
            assert engine.entered.wait(timeout=10), "Checkout never reached the decision engine"
            cart_repo = app.orchestrator._cart_repo
            assert cart_repo is not None
            in_progress = cart_repo.get(TENANT, created["cart"]["id"])
            assert in_progress is not None and in_progress.status == CartStatus.PROCESSING
            cancel_response = client.post(
                f"{ACP}/{session_id}/cancel",
                json_body={},
                headers=_headers("cancel-while-completing"),
            )
        finally:
            engine.release.set()
        completed = future.result(timeout=10)
    assert cancel_response is not None
    if cancel_response.status_code in (400, 409):
        return
    assert cancel_response.status_code == 200, cancel_response.body
    assert cancel_response.body["status"] == "canceled", cancel_response.body
    assert completed.body.get("result", {}).get("status") != "COMPLETED", {
        "cancel_response": cancel_response.body,
        "complete_response": completed.body,
    }
    session = app.acp_session_repo.get(TENANT, session_id)
    assert session is not None and session.status == "canceled"
