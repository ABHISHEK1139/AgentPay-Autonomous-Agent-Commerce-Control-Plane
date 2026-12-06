"""F-98: authorization must not stop observation before capture or failure."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from importlib import import_module
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from agentpay.adapters.in_memory.payment_repository import InMemoryPaymentRepository
from agentpay.adapters.in_memory.reconciliation_retry_repository import (
    InMemoryReconciliationRetryRepository,
)
from agentpay.application.ports.payment_port import PaymentRepository
from agentpay.application.ports.reconciliation_retry_port import ReconciliationRetryRepository
from agentpay.application.services.reconciliation_service import PaymentReconciler
from agentpay.domain.money import Money
from agentpay.domain.payments import PaymentAttempt, PaymentStatus
from agentpay.infrastructure.database.models import Base
from agentpay.infrastructure.database.repositories.payment_repository import (
    SqlAlchemyPaymentRepository,
)
from agentpay.infrastructure.database.repositories.reconciliation_retry_repository import (
    SqlAlchemyReconciliationRetryRepository,
)


@pytest.mark.parametrize("runtime", ["agentpay.workers.worker", "agentpay_worker.worker"])
@pytest.mark.parametrize("adapter", ["memory", "sql"])
@pytest.mark.parametrize("initial", [PaymentStatus.PENDING, PaymentStatus.AUTHORIZED])
@pytest.mark.parametrize("terminal", [PaymentStatus.CAPTURED, PaymentStatus.FAILED])
def test_worker_tracks_authorized_payment_through_terminal_observation(
    runtime: str,
    adapter: str,
    initial: PaymentStatus,
    terminal: PaymentStatus,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[5] / "apps/worker/src"))
    module = import_module(runtime)
    now = datetime(2026, 12, 6, tzinfo=UTC)
    clock = Mock(wraps=datetime)
    clock.now.return_value = now
    monkeypatch.setattr(module, "datetime", clock)
    monkeypatch.setattr("agentpay.application.services.reconciliation_service.datetime", clock)
    engine = create_engine(f"sqlite:///{tmp_path / 'authorized.db'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine)
    payments: PaymentRepository = (
        SqlAlchemyPaymentRepository(sessions) if adapter == "sql" else InMemoryPaymentRepository()
    )
    retries: ReconciliationRetryRepository = (
        SqlAlchemyReconciliationRetryRepository(sessions)
        if adapter == "sql"
        else InMemoryReconciliationRetryRepository()
    )
    attempt = PaymentAttempt(
        "attempt",
        "intent",
        "tenant",
        Money(1000, "USD"),
        initial,
        "key",
        "test",
        created_at=now - timedelta(hours=1),
    )
    payments.save("tenant", attempt)
    authorized = attempt.transition_to(PaymentStatus.AUTHORIZED)
    provider = Mock()
    provider.get_payment.side_effect = [authorized, authorized.transition_to(terminal)]
    reconciler = PaymentReconciler(payment_provider=provider, payment_repo=payments)

    def worker() -> Any:
        return module.BackgroundWorker(
            payment_repo=payments,
            payment_reconciler=reconciler,
            reconciliation_retry_repo=retries,
            reconciliation_initial_backoff_seconds=2,
        )

    try:
        assert worker().run_once()["reconciled_payments"] == 0
        state = retries.get("tenant", "attempt")
        assert state is not None and not state.completed and state.attempt_count == 1
        stored = payments.get("tenant", "attempt")
        assert stored is not None and stored.status is PaymentStatus.AUTHORIZED
        clock.now.return_value = state.next_retry_at
        assert worker().run_once()["reconciled_payments"] == 1
        stored = payments.get("tenant", "attempt")
        assert stored is not None and stored.status is terminal
        state = retries.get("tenant", "attempt")
        assert state is not None and state.completed and state.attempt_count == 2
        assert worker().run_once()["reconciled_payments"] == 0
        assert provider.get_payment.call_count == 2
    finally:
        engine.dispose()
