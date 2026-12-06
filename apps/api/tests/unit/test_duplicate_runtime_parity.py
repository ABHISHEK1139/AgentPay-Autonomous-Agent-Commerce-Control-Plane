"""Differential parity tests for duplicate worker runtimes and SDK clients (Task 15.2, TD-006).

Validates: Requirements 10.9.
Compares:
1. `agentpay.workers.worker.BackgroundWorker` & `agentpay.workers.dispatcher.OutboxDispatcher`
   vs `agentpay_worker.worker.BackgroundWorker` & `agentpay_worker.dispatcher.OutboxDispatcher`.
2. `agentpay.client.AgentPay` vs `agentpay_sdk.client.AgentPay`.
"""

from __future__ import annotations

import inspect
import io
import json
import urllib.error
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from agentpay_sdk.client import AgentPay as SdkClient
from agentpay_sdk.client import AgentPayClientError as SdkClientError
from agentpay_worker.dispatcher import OutboxDispatcher as PkgOutboxDispatcher
from agentpay_worker.worker import BackgroundWorker as PkgBackgroundWorker
from test_purchase_flow import setup_orchestrator

from agentpay.adapters.in_memory.approval_repository import InMemoryApprovalRepository
from agentpay.adapters.in_memory.outbox_repository import InMemoryOutboxRepository
from agentpay.adapters.in_memory.payment_repository import InMemoryPaymentRepository
from agentpay.api.app import AgentPayApiApp, ApiTestClient
from agentpay.application.services.event_bus import EventBus
from agentpay.client import AgentPay as ApiClient
from agentpay.client import AgentPayClientError as ApiClientError
from agentpay.domain.approval import Approval, ApprovalBinding, ApprovalStatus
from agentpay.domain.identity import UserRole
from agentpay.domain.money import Money
from agentpay.domain.outbox import OutboxEvent
from agentpay.domain.payments import PaymentAttempt, PaymentStatus
from agentpay.workers.dispatcher import OutboxDispatcher as ApiOutboxDispatcher
from agentpay.workers.worker import BackgroundWorker as ApiBackgroundWorker


class _StubReconciler:
    def __init__(self, target_status: PaymentStatus = PaymentStatus.CAPTURED) -> None:
        self.target_status = target_status
        self.calls: list[str] = []

    def reconcile_timeout(self, attempt: PaymentAttempt) -> PaymentAttempt:
        self.calls.append(attempt.attempt_id)
        return attempt.transition_to(self.target_status)


def _seed_worker_state() -> tuple[
    InMemoryOutboxRepository, InMemoryPaymentRepository, InMemoryApprovalRepository
]:
    now = datetime.now(UTC)
    outbox = InMemoryOutboxRepository()
    outbox.save(
        OutboxEvent(
            event_id="evt_parity_01",
            tenant_id="tenant_01",
            event_type="ORDER_CREATED",
            aggregate_type="Order",
            aggregate_id="ord_1",
            payload={"order_id": "ord_1"},
            created_at=now - timedelta(seconds=10),
        )
    )
    payments = InMemoryPaymentRepository()
    payments.save(
        "tenant_01",
        PaymentAttempt(
            attempt_id="att_parity_01",
            intent_id="intent_parity_01",
            tenant_id="tenant_01",
            amount=Money(1000, "INR"),
            status=PaymentStatus.UNKNOWN,
            idempotency_key="idem_parity_01",
            provider="mock",
            created_at=now - timedelta(seconds=600),
            updated_at=now - timedelta(seconds=600),
        ),
    )
    approvals = InMemoryApprovalRepository()
    approvals.save(
        "tenant_01",
        Approval(
            approval_id="appr_parity_01",
            tenant_id="tenant_01",
            binding=ApprovalBinding(
                action_id="act_1",
                action_version=1,
                tenant_id="tenant_01",
                principal_id="user_01",
                agent_id="agent_01",
                merchant_id="merch_01",
                resource_id="var_01",
                amount=Money(500000, "INR"),
                currency="INR",
            ),
            reason="High amount",
            status=ApprovalStatus.PENDING,
            requested_at=now - timedelta(seconds=7200),
        ),
    )
    return outbox, payments, approvals


def test_worker_runtime_signature_and_execution_parity() -> None:
    """Verify agentpay.workers and agentpay_worker have identical signatures and run_once behavior."""
    assert inspect.signature(ApiBackgroundWorker.__init__) == inspect.signature(
        PkgBackgroundWorker.__init__
    )
    assert inspect.signature(ApiOutboxDispatcher.__init__) == inspect.signature(
        PkgOutboxDispatcher.__init__
    )

    outbox_a, pay_a, appr_a = _seed_worker_state()
    outbox_b, pay_b, appr_b = _seed_worker_state()
    bus_a = EventBus()
    bus_b = EventBus()
    events_a: list[str] = []
    events_b: list[str] = []
    bus_a.subscribe("ORDER_CREATED", lambda ev: events_a.append(ev.event_id))
    bus_b.subscribe("ORDER_CREATED", lambda ev: events_b.append(ev.event_id))

    worker_a = ApiBackgroundWorker(
        outbox_repo=outbox_a,
        event_bus=bus_a,
        payment_repo=pay_a,
        payment_reconciler=_StubReconciler(),
        approval_repo=appr_a,
        worker_id="wrk_parity",
    )
    worker_b = PkgBackgroundWorker(
        outbox_repo=outbox_b,
        event_bus=bus_b,
        payment_repo=pay_b,
        payment_reconciler=_StubReconciler(),
        approval_repo=appr_b,
        worker_id="wrk_parity",
    )

    stats_a = worker_a.run_once()
    stats_b = worker_b.run_once()
    assert (
        stats_a
        == stats_b
        == {
            "outbox_dispatched": 1,
            "outbox_failed": 0,
            "reconciled_payments": 1,
            "expired_approvals": 1,
            "recovered_checkouts": 0,
        }
    )
    assert events_a == events_b == ["evt_parity_01"]

    exp_a = appr_a.get("tenant_01", "appr_parity_01")
    exp_b = appr_b.get("tenant_01", "appr_parity_01")
    assert exp_a is not None and exp_b is not None
    assert exp_a.status == exp_b.status == ApprovalStatus.EXPIRED


def test_sdk_client_signature_and_behavior_parity() -> None:
    """Verify agentpay.client and agentpay_sdk.client share identical interfaces and results."""
    for cls_a, cls_b in ((ApiClient, SdkClient),):
        assert list(inspect.signature(cls_a.__init__).parameters) == list(
            inspect.signature(cls_b.__init__).parameters
        )

    orch, *_ = setup_orchestrator()
    app = AgentPayApiApp(orchestrator=orch)
    helper = ApiTestClient(app)
    api_key = helper.create_api_key(
        tenant_id="tenant_01", principal_id="operator_01", role=UserRole.ADMIN
    )

    c_api = ApiClient(api_key=api_key, tenant_id="tenant_01", app=app, timeout=15.0)
    c_sdk = SdkClient(api_key=api_key, tenant_id="tenant_01", app=app, timeout=15.0)

    assert c_api.timeout == c_sdk.timeout == 15.0
    assert c_api.catalog.list_products(query="Laptop") == c_sdk.catalog.list_products(
        query="Laptop"
    )
    assert c_api.catalog.search_products("Laptop") == c_sdk.catalog.search_products("Laptop")
    assert c_api.catalog.get_product("prod_01") == c_sdk.catalog.get_product("prod_01")
    assert c_api.catalog.get_inventory("var_01") == c_sdk.catalog.get_inventory("var_01")
    assert c_api.emergency.get_status() == c_sdk.emergency.get_status()
    assert hasattr(c_api.approvals, "execute") and hasattr(c_sdk.approvals, "execute")

    # Verify non-JSON HTTPError handling parity across remote HTTP calls
    for client_obj, exc_cls in ((c_api, ApiClientError), (c_sdk, SdkClientError)):
        remote = client_obj.__class__(
            api_key=api_key, base_url="http://127.0.0.1:9999", timeout=5.0
        )
        http_err = urllib.error.HTTPError(
            "http://127.0.0.1:9999/agent/catalog",
            502,
            "Bad Gateway",
            hdrs={},  # type: ignore[arg-type]
            fp=io.BytesIO(b"<html>502 Bad Gateway</html>"),
        )
        with (
            patch("urllib.request.urlopen", side_effect=http_err) as mock_open,
            pytest.raises(exc_cls) as exc_info,
        ):
            remote.catalog.list_products(query="laptop")
        err = exc_info.value
        assert isinstance(err, (ApiClientError, SdkClientError))
        assert err.status_code == 502
        assert err.code == "HTTP_ERROR"
        assert "502 Bad Gateway" in err.message
        assert mock_open.call_args.kwargs.get("timeout") == 5.0
        assert json.loads(json.dumps({"code": err.code}))["code"] == "HTTP_ERROR"
