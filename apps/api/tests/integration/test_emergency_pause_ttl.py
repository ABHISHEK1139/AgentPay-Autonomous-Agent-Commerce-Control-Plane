"""Integration test for emergency pause TTL cache propagation across replicas (Task 11.4, Req 13.4, F-22)."""

from __future__ import annotations

from pathlib import Path

from agentpay.infrastructure.database.repositories.emergency_pause_repository import (
    SqlAlchemyEmergencyPauseRepository,
)
from agentpay.infrastructure.database.session import (
    create_database_engine,
    create_session_factory,
    init_db,
)


class _FakeClock:
    def __init__(self, initial: float = 100.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def test_emergency_pause_and_resume_propagate_within_2_seconds_via_ttl_cache(
    tmp_path: Path,
) -> None:
    """Task 11.4: Pause on instance A and resume on instance B propagate within <= 2 seconds."""
    db_url = f"sqlite:///{tmp_path / 'pause_ttl.db'}"
    engine = create_database_engine(db_url)
    init_db(engine)
    sf = create_session_factory(engine)

    clock_a = _FakeClock(100.0)
    clock_b = _FakeClock(100.0)
    repo_a = SqlAlchemyEmergencyPauseRepository(sf, cache_ttl_seconds=1.0, time_func=clock_a)
    repo_b = SqlAlchemyEmergencyPauseRepository(sf, cache_ttl_seconds=1.0, time_func=clock_b)

    # Warm cache on B as unpaused at t=100.0
    assert repo_b.is_paused_for("tenant_01") is False

    # Instance A pauses at t=100.0
    repo_a.pause(operator_id="op_01", reason="Incident", scope="ALL")
    assert repo_a.is_paused_for("tenant_01") is True

    # Within TTL (< 1.0s), B serves cached False
    clock_b.advance(0.5)
    assert repo_b.is_paused_for("tenant_01") is False

    # After 1.0s TTL expires (<= 2.0s bound), B sees paused=True
    clock_b.advance(0.6)
    assert repo_b.is_paused_for("tenant_01") is True

    # Instance B resumes at t=101.1; A still caches True until TTL expires, then sees False within <= 2s
    assert repo_a.is_paused_for("tenant_01") is True
    repo_b.resume(operator_id="op_01", scope="ALL")
    assert repo_b.is_paused_for("tenant_01") is False

    clock_a.advance(1.1)
    assert repo_a.is_paused_for("tenant_01") is False
