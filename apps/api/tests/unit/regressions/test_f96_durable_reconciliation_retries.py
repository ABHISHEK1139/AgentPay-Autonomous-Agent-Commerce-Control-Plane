"""F-96: restart-safe budgets, crash scheduling, fencing and tenant isolation."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta, timezone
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
from agentpay.application.ports.reconciliation_retry_port import (
    ReconciliationRetryClaim,
    ReconciliationRetryRepository,
)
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

NOW = datetime(2026, 12, 6, tzinfo=UTC)


@pytest.mark.parametrize("runtime", ["agentpay.workers.worker", "agentpay_worker.worker"])
@pytest.mark.parametrize("adapter", ["memory", "sql"])
@pytest.mark.parametrize(
    ("delay_stage", "status"),
    [
        ("payment_read", PaymentStatus.UNKNOWN),
        ("payment_read", PaymentStatus.PENDING),
        ("provider_id_setup", PaymentStatus.PENDING),
    ],
)
def test_real_reconciler_does_not_poll_after_pre_provider_wait_loses_lease(
    runtime: str,
    adapter: str,
    delay_stage: str,
    status: PaymentStatus,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[5] / "apps/worker/src"))
    module = import_module(runtime)
    clock = Mock(wraps=datetime)
    clock.now.return_value = NOW
    monkeypatch.setattr(module, "datetime", clock)
    monkeypatch.setattr("agentpay.application.services.reconciliation_service.datetime", clock)
    engine = create_engine(f"sqlite:///{tmp_path / 'pre-provider-wait.db'}")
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
        "tenant-a",
        Money(1000, "USD"),
        status,
        "key",
        "test",
        provider_payment_id="provider-payment",
        created_at=NOW - timedelta(hours=1),
    )
    payments.save("tenant-a", attempt)
    successors: list[ReconciliationRetryClaim] = []

    def wait_and_reclaim() -> None:
        if successors:
            return
        clock.now.return_value = NOW + timedelta(seconds=5)
        successor = retries.try_claim(
            "tenant-a",
            "attempt",
            now=clock.now.return_value,
            max_attempts=2,
            initial_backoff_seconds=0,
            max_backoff_seconds=0,
            lease_seconds=5,
        )
        assert successor is not None and successor.attempt_count == 2
        successors.append(successor)

    read_payment = payments.get

    def delayed_read(tenant_id: str, attempt_id: str) -> PaymentAttempt | None:
        result = read_payment(tenant_id, attempt_id)
        if delay_stage == "payment_read":
            wait_and_reclaim()
        return result

    monkeypatch.setattr(payments, "get", delayed_read)
    provider = Mock()
    captured = attempt.transition_to(PaymentStatus.CAPTURED)
    provider.get_payment.return_value = captured
    provider.reconcile_timeout.return_value = captured
    if delay_stage == "provider_id_setup":
        provider.register_provider_payment_id.side_effect = lambda *_: wait_and_reclaim()
    reconciler = PaymentReconciler(provider, payments)
    worker = module.BackgroundWorker(
        payment_repo=payments,
        payment_reconciler=reconciler,
        reconciliation_retry_repo=retries,
        max_reconciliation_retries=2,
        reconciliation_initial_backoff_seconds=0,
        reconciliation_max_backoff_seconds=0,
        reconciliation_lease_seconds=5,
    )
    try:
        assert worker.run_once()["reconciled_payments"] == 0
        assert len(successors) == 1
        provider.get_payment.assert_not_called()
        provider.reconcile_timeout.assert_not_called()
        state = retries.get("tenant-a", "attempt")
        assert state is not None and state.attempt_count == 2 and not state.completed
        assert state.locked_until == successors[0].locked_until
        stored = read_payment("tenant-a", "attempt")
        assert stored is not None and stored.status is status
    finally:
        engine.dispose()


@pytest.mark.parametrize("runtime", ["agentpay.workers.worker", "agentpay_worker.worker"])
@pytest.mark.parametrize("adapter", ["memory", "sql"])
@pytest.mark.parametrize("claim_delay_seconds", [5, 6])
def test_claim_expired_during_storage_wait_never_starts_provider_poll(
    runtime: str,
    adapter: str,
    claim_delay_seconds: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[5] / "apps/worker/src"))
    module = import_module(runtime)
    clock = Mock(wraps=datetime)
    clock.now.return_value = NOW
    monkeypatch.setattr(module, "datetime", clock)
    engine = create_engine(f"sqlite:///{tmp_path / 'delayed-claim.db'}")
    Base.metadata.create_all(engine)
    repo: ReconciliationRetryRepository = (
        SqlAlchemyReconciliationRetryRepository(sessionmaker(engine))
        if adapter == "sql"
        else InMemoryReconciliationRetryRepository()
    )
    reserve = repo.try_claim

    def delayed_claim(*args: Any, **kwargs: Any) -> ReconciliationRetryClaim | None:
        token = reserve(*args, **kwargs)
        if token is not None and token.attempt_count == 1:
            # Simulate a storage lock/commit wait consuming the whole lease.
            clock.now.return_value = NOW + timedelta(seconds=claim_delay_seconds)
        return token

    monkeypatch.setattr(repo, "try_claim", delayed_claim)
    finish_spy = Mock(wraps=repo.finish)
    monkeypatch.setattr(repo, "finish", finish_spy)
    payments = InMemoryPaymentRepository()
    attempt = PaymentAttempt(
        "attempt",
        "intent",
        "tenant-a",
        Money(1000, "USD"),
        PaymentStatus.UNKNOWN,
        "key",
        "test",
        created_at=NOW - timedelta(hours=1),
    )
    payments.save("tenant-a", attempt)
    reconciler = Mock(reconcile_timeout=Mock(return_value=attempt))

    def worker() -> Any:
        return module.BackgroundWorker(
            payment_repo=payments,
            payment_reconciler=reconciler,
            reconciliation_retry_repo=repo,
            max_reconciliation_retries=2,
            reconciliation_initial_backoff_seconds=10,
            reconciliation_max_backoff_seconds=15,
            reconciliation_lease_seconds=5,
        )

    try:
        assert worker().run_once()["reconciled_payments"] == 0
        reconciler.reconcile_timeout.assert_not_called()
        finish_spy.assert_not_called()
        state = repo.get("tenant-a", "attempt")
        assert state is not None and state.attempt_count == 1 and not state.completed
        assert state.locked_until == NOW + timedelta(seconds=5)
        assert state.next_retry_at == NOW + timedelta(seconds=10)
        # An expired reservation still consumes its slot and preserves backoff/cap.
        assert worker().run_once()["reconciled_payments"] == 0
        reconciler.reconcile_timeout.assert_not_called()
        clock.now.return_value = NOW + timedelta(seconds=10)
        assert worker().run_once()["reconciled_payments"] == 0
        reconciler.reconcile_timeout.assert_called_once_with(attempt)
        clock.now.return_value = NOW + timedelta(days=1)
        assert worker().run_once()["reconciled_payments"] == 0
        reconciler.reconcile_timeout.assert_called_once_with(attempt)
        state = repo.get("tenant-a", "attempt")
        assert state is not None and state.attempt_count == 2 and not state.completed
    finally:
        engine.dispose()


@pytest.mark.parametrize("adapter", ["memory", "sql"])
@pytest.mark.parametrize("expired", [False, True])
def test_completion_uses_instants_across_timezone_offsets(
    adapter: str, expired: bool, tmp_path: Path
) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'zones.db'}")
    Base.metadata.create_all(engine)
    repo: ReconciliationRetryRepository = (
        SqlAlchemyReconciliationRetryRepository(sessionmaker(engine))
        if adapter == "sql"
        else InMemoryReconciliationRetryRepository()
    )
    try:
        token = claim(repo)
        assert token is not None
        instant = NOW + timedelta(seconds=120 if expired else 0)
        offset = timezone(timedelta(hours=-5 if expired else 5))
        assert finish(repo, token, instant.astimezone(offset)) is (not expired)
        state = repo.get("tenant-a", "attempt")
        assert state is not None
        assert state.next_retry_at == NOW + timedelta(seconds=10)
    finally:
        engine.dispose()


@pytest.mark.parametrize("runtime", ["agentpay.workers.worker", "agentpay_worker.worker"])
@pytest.mark.parametrize("adapter", ["memory", "sql"])
def test_each_payment_claim_uses_current_time_after_slow_prior_poll(
    runtime: str, adapter: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[5] / "apps/worker/src"))
    module = import_module(runtime)
    clock = Mock(wraps=datetime)
    clock.now.return_value = NOW
    monkeypatch.setattr(module, "datetime", clock)
    engine = create_engine(f"sqlite:///{tmp_path / 'slow.db'}")
    Base.metadata.create_all(engine)
    repo: ReconciliationRetryRepository = (
        SqlAlchemyReconciliationRetryRepository(sessionmaker(engine))
        if adapter == "sql"
        else InMemoryReconciliationRetryRepository()
    )
    payments = InMemoryPaymentRepository()
    for attempt_id in ("first", "attempt"):
        payments.save(
            "tenant-a",
            PaymentAttempt(
                attempt_id,
                "intent",
                "tenant-a",
                Money(1000, "USD"),
                PaymentStatus.UNKNOWN,
                attempt_id,
                "test",
                created_at=NOW - timedelta(hours=1),
            ),
        )
    later = NOW + timedelta(seconds=61)
    observed: list[tuple[bool, bool]] = []

    def poll(attempt: PaymentAttempt) -> PaymentAttempt:
        if attempt.attempt_id == "first":
            clock.now.return_value = later
        else:
            state = repo.get("tenant-a", "attempt")
            assert state is not None and state.locked_until is not None
            observed.append((state.locked_until > later, claim(repo, later) is None))
        return attempt

    worker = module.BackgroundWorker(
        payment_repo=payments,
        payment_reconciler=Mock(reconcile_timeout=poll),
        reconciliation_retry_repo=repo,
        reconciliation_initial_backoff_seconds=10,
        reconciliation_max_backoff_seconds=15,
    )
    try:
        assert worker.run_once()["reconciled_payments"] == 0
        assert observed == [(True, True)]
        state = repo.get("tenant-a", "attempt")
        assert state is not None and state.locked_until is None
        assert state.attempt_count == 1
        assert state.next_retry_at == later + timedelta(seconds=10)
    finally:
        engine.dispose()


@pytest.mark.parametrize("runtime", ["agentpay.workers.worker", "agentpay_worker.worker"])
@pytest.mark.parametrize("result", [None, Mock(), Mock(status="CAPTURED")])
def test_missing_or_untyped_reconciliation_result_keeps_retry_unresolved(
    runtime: str, result: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[5] / "apps/worker/src"))
    module = import_module(runtime)
    payments = InMemoryPaymentRepository()
    payments.save(
        "tenant-a",
        PaymentAttempt(
            "attempt",
            "intent",
            "tenant-a",
            Money(1000, "USD"),
            PaymentStatus.UNKNOWN,
            "key",
            "test",
            created_at=datetime.now(UTC) - timedelta(hours=1),
        ),
    )
    worker = module.BackgroundWorker(
        payment_repo=payments, payment_reconciler=Mock(reconcile_timeout=lambda _: result)
    )
    assert worker.run_once()["reconciled_payments"] == 0
    state = worker.reconciliation_retry_repo.get("tenant-a", "attempt")
    assert state is not None and not state.completed and state.attempt_count == 1


def claim(
    repo: ReconciliationRetryRepository,
    at: datetime = NOW,
    tenant: str = "tenant-a",
    cap: int = 3,
) -> ReconciliationRetryClaim | None:
    return repo.try_claim(
        tenant,
        "attempt",
        now=at,
        max_attempts=cap,
        initial_backoff_seconds=10,
        max_backoff_seconds=15,
        lease_seconds=5,
    )


def finish(
    repo: ReconciliationRetryRepository,
    token: ReconciliationRetryClaim,
    at: datetime = NOW,
    resolved: bool = False,
) -> bool:
    return repo.finish(
        token,
        now=at,
        resolved=resolved,
        initial_backoff_seconds=10,
        max_backoff_seconds=15,
    )


@pytest.mark.parametrize("adapter", ["memory", "sql"])
def test_retry_claims_are_tenant_scoped_fenced_and_bounded(adapter: str, tmp_path: Path) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'retry.db'}")
    Base.metadata.create_all(engine)
    repo: ReconciliationRetryRepository = (
        SqlAlchemyReconciliationRetryRepository(sessionmaker(engine))
        if adapter == "sql"
        else InMemoryReconciliationRetryRepository()
    )
    try:
        first = claim(repo)
        assert first is not None and first.attempt_count == 1
        assert claim(repo) is None
        assert claim(repo, tenant="tenant-b") is not None
        assert repo.get("tenant-unrelated", "attempt") is None
        # A crashed worker never calls finish. Backoff outlives this short lease.
        assert claim(repo, NOW + timedelta(seconds=6)) is None
        second_time = NOW + timedelta(seconds=10)
        second = claim(repo, second_time)
        assert second is not None and second.attempt_count == 2
        assert not finish(repo, first, second_time, resolved=True)
        assert finish(repo, second, second_time)
        assert not finish(repo, second, second_time, resolved=True)
        state = repo.get("tenant-a", "attempt")
        assert state is not None
        assert state.next_retry_at == second_time + timedelta(seconds=15)
        third = claim(repo, state.next_retry_at)
        assert third is not None and third.attempt_count == 3
        assert claim(repo, NOW + timedelta(days=1)) is None
        assert claim(repo, NOW + timedelta(days=1), tenant="tenant-b") is not None
    finally:
        engine.dispose()


@pytest.mark.parametrize("adapter", ["memory", "sql"])
def test_completed_retry_state_is_retained_and_cannot_reopen(adapter: str, tmp_path: Path) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'retry.db'}")
    Base.metadata.create_all(engine)
    repo: ReconciliationRetryRepository = (
        SqlAlchemyReconciliationRetryRepository(sessionmaker(engine))
        if adapter == "sql"
        else InMemoryReconciliationRetryRepository()
    )
    try:
        token = claim(repo)
        assert token is not None
        assert finish(repo, token, resolved=True)
        assert claim(repo, NOW + timedelta(days=1)) is None
        state = repo.get("tenant-a", "attempt")
        assert state is not None and state.completed and state.attempt_count == 1
        assert state.locked_until is None
    finally:
        engine.dispose()


def test_independent_sql_repositories_atomically_share_one_claim(tmp_path: Path) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'retry.db'}")
    Base.metadata.create_all(engine)
    try:

        def reserve(_index: int) -> ReconciliationRetryClaim | None:
            repo = SqlAlchemyReconciliationRetryRepository(sessionmaker(engine))
            return claim(repo)

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(reserve, range(16)))
        assert sum(token is not None for token in results) == 1
        state = SqlAlchemyReconciliationRetryRepository(sessionmaker(engine)).get(
            "tenant-a", "attempt"
        )
        assert state is not None and state.attempt_count == 1
    finally:
        engine.dispose()


@pytest.mark.parametrize("runtime", ["agentpay.workers.worker", "agentpay_worker.worker"])
@pytest.mark.parametrize("outcome", ["unresolved", "error", "crash"])
def test_sql_worker_backoff_and_cap_survive_engine_and_worker_recreation(
    runtime: str, outcome: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[5] / "apps/worker/src"))
    module = import_module(runtime)
    clock = Mock(wraps=datetime)
    clock.now.return_value = NOW
    monkeypatch.setattr(module, "datetime", clock)
    db_url = f"sqlite:///{tmp_path / 'restart.db'}"
    engine = create_engine(db_url)
    Base.metadata.create_all(engine)
    attempt = PaymentAttempt(
        attempt_id="attempt",
        tenant_id="tenant-a",
        intent_id="intent",
        amount=Money(1000, "USD"),
        idempotency_key="idempotency",
        status=PaymentStatus.UNKNOWN,
        provider="test",
        created_at=NOW - timedelta(hours=1),
    )
    SqlAlchemyPaymentRepository(sessionmaker(engine)).save("tenant-a", attempt)
    calls = 0

    def poll(_attempt: PaymentAttempt) -> PaymentAttempt:
        nonlocal calls
        calls += 1
        if outcome == "crash":
            raise SystemExit("simulated process termination")
        if outcome == "error":
            raise RuntimeError("provider unavailable")
        return _attempt

    # Each tick uses a new engine, repository, session factory and worker.
    for seconds, expected_calls in [(0, 1), (1, 1), (11, 2), (12, 2), (100, 2)]:
        engine.dispose()
        engine = create_engine(db_url)
        sessions = sessionmaker(engine)
        clock.now.return_value = NOW + timedelta(seconds=seconds)
        worker = module.BackgroundWorker(
            payment_repo=SqlAlchemyPaymentRepository(sessions),
            payment_reconciler=Mock(reconcile_timeout=poll),
            reconciliation_retry_repo=SqlAlchemyReconciliationRetryRepository(sessions),
            max_reconciliation_retries=2,
            reconciliation_initial_backoff_seconds=10,
            reconciliation_max_backoff_seconds=15,
            reconciliation_lease_seconds=5,
        )
        if outcome == "crash" and seconds in (0, 11):
            with pytest.raises(SystemExit, match="simulated process termination"):
                worker.run_once()
        else:
            assert worker.run_once()["reconciled_payments"] == 0
        assert calls == expected_calls
    state = SqlAlchemyReconciliationRetryRepository(sessions).get("tenant-a", "attempt")
    assert state is not None and state.attempt_count == 2
    engine.dispose()


@pytest.mark.parametrize("runtime", ["agentpay.workers.worker", "agentpay_worker.worker"])
def test_retry_storage_failure_prevents_provider_poll(
    runtime: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[5] / "apps/worker/src"))
    module = import_module(runtime)
    attempt = PaymentAttempt(
        "attempt",
        "intent",
        "tenant-a",
        Money(1000, "USD"),
        PaymentStatus.UNKNOWN,
        "key",
        "test",
        created_at=datetime.now(UTC) - timedelta(hours=1),
    )
    payments = Mock(list_by_status=lambda status: [attempt] if status == attempt.status else [])
    reconciler = Mock()
    retries = Mock()
    retries.try_claim.side_effect = RuntimeError("database unavailable")
    worker = module.BackgroundWorker(
        payment_repo=payments, payment_reconciler=reconciler, reconciliation_retry_repo=retries
    )
    with pytest.raises(RuntimeError, match="database unavailable"):
        worker.run_once()
    reconciler.reconcile_timeout.assert_not_called()


@pytest.mark.parametrize("adapter", ["memory", "sql"])
@pytest.mark.parametrize("cap", [0.5, 1.0, float("nan"), float("inf"), True, "5"])
def test_retry_caps_reject_nonintegers_before_persisting(
    adapter: str, cap: Any, tmp_path: Path
) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'invalid-cap.db'}")
    Base.metadata.create_all(engine)
    repo: ReconciliationRetryRepository = (
        SqlAlchemyReconciliationRetryRepository(sessionmaker(engine))
        if adapter == "sql"
        else InMemoryReconciliationRetryRepository()
    )
    try:
        with pytest.raises(ValueError, match="Retry cap must be a non-negative integer"):
            claim(repo, cap=cap)
        assert repo.get("tenant-a", "attempt") is None
    finally:
        engine.dispose()


@pytest.mark.parametrize("adapter", ["memory", "sql"])
def test_retry_schedule_rejects_unsafe_configuration(adapter: str, tmp_path: Path) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'retry.db'}")
    Base.metadata.create_all(engine)
    repo: Any = (
        SqlAlchemyReconciliationRetryRepository(sessionmaker(engine))
        if adapter == "sql"
        else InMemoryReconciliationRetryRepository()
    )
    try:
        for field, value in [
            ("lease_seconds", 0),
            ("max_attempts", -1),
            ("initial_backoff_seconds", float("nan")),
            ("max_backoff_seconds", -1),
        ]:
            settings: dict[str, Any] = {
                "now": NOW,
                "max_attempts": 3,
                "initial_backoff_seconds": 1,
                "max_backoff_seconds": 10,
                "lease_seconds": 5,
            }
            settings[field] = value
            with pytest.raises(ValueError):
                repo.try_claim("tenant-a", "attempt", **settings)
    finally:
        engine.dispose()
