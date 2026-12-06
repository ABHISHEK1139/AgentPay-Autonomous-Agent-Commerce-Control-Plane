"""Part B outbox regressions for concurrent delivery and stale lease completion."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from importlib import import_module
from pathlib import Path
from threading import Event
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from agentpay.adapters.in_memory.outbox_repository import InMemoryOutboxRepository
from agentpay.application.services.event_bus import EventBus
from agentpay.domain.outbox import OutboxEvent, OutboxStatus
from agentpay.infrastructure.database.base import Base
from agentpay.infrastructure.database.repositories.outbox_repository import (
    SqlAlchemyOutboxRepository,
)


def test_event_bus_reserves_event_before_running_subscribers() -> None:
    """An overlapping publish of an in-flight event must not invoke its handler twice."""
    event = OutboxEvent(
        tenant_id="tenant_a",
        event_type="part_b.effect",
        aggregate_type="order",
        aggregate_id="order_a",
        payload={},
    )
    bus = EventBus()
    first_entered = Event()
    release_first = Event()
    delivered: list[str] = []

    def handler(message: OutboxEvent) -> None:
        delivered.append(message.event_id)
        if len(delivered) == 1:
            first_entered.set()
            assert release_first.wait(timeout=5), "Test failed to release first subscriber"

    bus.subscribe(event.event_type, handler)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first_publish = pool.submit(bus.publish, event)
        try:
            assert first_entered.wait(timeout=5), "First subscriber did not start"
            with pytest.raises(RuntimeError, match="already being delivered"):
                bus.publish(event)
        finally:
            release_first.set()
        assert first_publish.result(timeout=5) == 1
    assert delivered == [event.event_id]
    assert bus.publish(event) == 0


@pytest.mark.parametrize("adapter", ["memory", "sql"])
def test_late_worker_failure_does_not_reopen_dispatched_event(adapter: str) -> None:
    """A worker whose lease expired must not undo a replacement worker's completion."""
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    repo: SqlAlchemyOutboxRepository | InMemoryOutboxRepository
    if adapter == "sql":
        repo = SqlAlchemyOutboxRepository(sessionmaker(bind=engine))
    else:
        repo = InMemoryOutboxRepository()
    event = OutboxEvent(
        tenant_id="tenant_a",
        event_type="part_b.effect",
        aggregate_type="order",
        aggregate_id="order_a",
        payload={},
    )
    if isinstance(repo, SqlAlchemyOutboxRepository):
        repo.save(event.tenant_id, event)
    else:
        repo.save(event)
    now = datetime.now(UTC)
    first = repo.claim_pending("worker_a", lease_seconds=1, at=now)
    assert [item.event_id for item in first] == [event.event_id]
    replacement = repo.claim_pending("worker_b", lease_seconds=30, at=now + timedelta(seconds=2))
    assert [item.event_id for item in replacement] == [event.event_id]
    repo.mark_dispatched(event.tenant_id, event.event_id)
    # A's handler finishes late after B delivered successfully. The original API
    # had no ownership fence; even legacy calls must not reopen a terminal event.
    repo.record_failure(
        event.tenant_id,
        event.event_id,
        "worker_a late failure",
        at=now + timedelta(seconds=3),
    )
    persisted = repo.get(event.tenant_id, event.event_id)
    assert persisted is not None
    assert persisted.status is OutboxStatus.DISPATCHED, (
        "A stale failure reopened a completed event for duplicate dispatch"
    )
    assert repo.claim_pending("worker_c", at=now + timedelta(seconds=10)) == []
    engine.dispose()


@pytest.mark.parametrize("adapter", ["memory", "sql"])
@pytest.mark.parametrize("replacement_worker", ["worker_a", "worker_b"])
def test_replaced_claim_cannot_complete_or_fail_current_lease(
    adapter: str, replacement_worker: str
) -> None:
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    repo: SqlAlchemyOutboxRepository | InMemoryOutboxRepository
    if adapter == "sql":
        repo = SqlAlchemyOutboxRepository(sessionmaker(bind=engine))
    else:
        repo = InMemoryOutboxRepository()
    event = OutboxEvent("tenant_a", "part_b.effect", "order", "order_a", {})
    if isinstance(repo, SqlAlchemyOutboxRepository):
        repo.save("tenant_a", event)
    else:
        repo.save(event)
    now = datetime.now(UTC)
    original = repo.claim_pending("worker_a", lease_seconds=1, at=now)[0]
    replacement = repo.claim_pending(
        replacement_worker, lease_seconds=120, at=now + timedelta(seconds=2)
    )[0]
    assert original.locked_by == "worker_a"
    assert original.locked_until == now + timedelta(seconds=1)
    assert not repo.mark_dispatched(
        "tenant_a", event.event_id, worker_id="worker_a", locked_until=original.locked_until
    )
    assert not repo.record_failure(
        "tenant_a",
        event.event_id,
        "stale failure",
        worker_id="worker_a",
        locked_until=original.locked_until,
    )
    current = repo.get("tenant_a", event.event_id)
    assert current is not None and current.status is OutboxStatus.PROCESSING
    assert current.locked_by == replacement_worker
    assert current.locked_until == replacement.locked_until
    assert repo.mark_dispatched(
        "tenant_a",
        event.event_id,
        worker_id=replacement_worker,
        locked_until=replacement.locked_until,
    )
    assert not repo.record_failure(
        "tenant_a",
        event.event_id,
        "late failure",
        worker_id=replacement_worker,
        locked_until=replacement.locked_until,
    )
    engine.dispose()


@pytest.mark.parametrize("adapter", ["memory", "sql"])
def test_expired_claim_cannot_acknowledge_before_replacement(adapter: str) -> None:
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    repo: SqlAlchemyOutboxRepository | InMemoryOutboxRepository
    if adapter == "sql":
        repo = SqlAlchemyOutboxRepository(sessionmaker(bind=engine))
    else:
        repo = InMemoryOutboxRepository()
    event = OutboxEvent("tenant_a", "part_b.effect", "order", "order_a", {})
    if isinstance(repo, SqlAlchemyOutboxRepository):
        repo.save("tenant_a", event)
    else:
        repo.save(event)
    claim = repo.claim_pending(
        "worker_a", lease_seconds=1, at=datetime.now(UTC) - timedelta(seconds=2)
    )[0]
    assert not repo.mark_dispatched(
        "tenant_a", event.event_id, worker_id="worker_a", locked_until=claim.locked_until
    )
    assert not repo.record_failure(
        "tenant_a", event.event_id, "expired", worker_id="worker_a", locked_until=claim.locked_until
    )
    current = repo.get("tenant_a", event.event_id)
    assert current is not None and current.status is OutboxStatus.PROCESSING
    assert len(repo.claim_pending("worker_b")) == 1
    engine.dispose()


@pytest.mark.parametrize("runtime", ["agentpay.workers.dispatcher", "agentpay_worker.dispatcher"])
def test_dispatcher_leaves_inflight_delivery_for_retry_until_it_can_acknowledge(
    runtime: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.syspath_prepend(
        str(Path(__file__).resolve().parents[5] / "apps" / "worker" / "src")
    )
    dispatcher_class = import_module(runtime).OutboxDispatcher
    repo = InMemoryOutboxRepository()
    event = OutboxEvent("tenant_a", "part_b.effect", "order", "order_a", {})
    repo.save(event)
    bus = EventBus()
    first_entered = Event()
    release_first = Event()
    delivered: list[str] = []

    def handler(message: OutboxEvent) -> None:
        delivered.append(message.event_id)
        first_entered.set()
        assert release_first.wait(timeout=5)

    bus.subscribe(event.event_type, handler)
    dispatcher = dispatcher_class(repo, bus, worker_id="worker_b", lease_seconds=30)
    now = datetime.now(UTC)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first_publish = pool.submit(bus.publish, event)
        try:
            assert first_entered.wait(timeout=5)
            assert dispatcher.dispatch_batch() == (0, 0)
            current = repo.get("tenant_a", event.event_id)
            assert current is not None and current.status is OutboxStatus.PROCESSING
            assert current.locked_by == "worker_b"
            assert current.retry_count == 0
        finally:
            release_first.set()
        assert first_publish.result(timeout=5) == 1
    # Advance the claim clock so the unfinished acknowledgement can be recovered.
    claim_pending = repo.claim_pending
    with patch.object(repo, "claim_pending") as claim:
        claim.side_effect = lambda **kwargs: claim_pending(at=now + timedelta(seconds=31), **kwargs)
        assert dispatcher.dispatch_batch() == (1, 0)
    current = repo.get("tenant_a", event.event_id)
    assert current is not None and current.status is OutboxStatus.DISPATCHED
    assert delivered == [event.event_id]


def test_event_bus_failed_delivery_can_retry_and_dedup_is_tenant_scoped() -> None:
    bus = EventBus()
    calls = 0

    def handler(_event: OutboxEvent) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ValueError("Transient failure before completion")

    bus.subscribe("part_b.effect", handler)
    first = OutboxEvent("tenant_a", "part_b.effect", "order", "order_a", {}, event_id="shared_id")
    second = OutboxEvent("tenant_b", "part_b.effect", "order", "order_b", {}, event_id="shared_id")
    with pytest.raises(RuntimeError, match="Transient failure"):
        bus.publish(first)
    assert bus.publish(first) == 1
    assert bus.publish(first) == 0
    assert bus.publish(second) == 1
    assert calls == 3
