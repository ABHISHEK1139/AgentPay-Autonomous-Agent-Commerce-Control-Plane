"""Regression reproduction for Finding F-22 (Task 11.1).

Validates: Requirements 2.2, 2.3, 13.4, F-22, ADR-0011, Design C8.
Issue: Emergency pause keeps process-local sets; resume on replica B leaves replica A paused forever.
"""

from __future__ import annotations

from pathlib import Path

from agentpay.api.factory import create_app
from agentpay.infrastructure.database.session import create_database_engine, init_db


def test_f22_pause_resume_propagates_across_replicas(tmp_path: Path) -> None:
    """F-22: Emergency resume on replica B must unpause replica A across shared persistence."""
    db_file = tmp_path / "f22_test.db"
    db_url = f"sqlite:///{db_file}"
    engine = create_database_engine(db_url)
    init_db(engine)

    app_a = create_app(database_url=db_url)
    app_b = create_app(database_url=db_url)

    # 1. Replica A pauses platform
    app_a.pause_emergency(operator_id="admin_01", reason="Incident", scope="ALL")
    assert bool(app_a.is_emergency_paused) is True
    assert bool(app_b.is_emergency_paused) is True

    # 2. Replica B resumes platform
    app_b.resume_emergency(operator_id="admin_01", scope="ALL")
    assert bool(app_b.is_emergency_paused) is False

    # UNMODIFIED: Replica A retains self._emergency_paused = True in memory and remains paused forever
    # FIXED: Replica A checks authoritative shared store and reflects resumed state
    assert not bool(app_a.is_emergency_paused), (
        "Replica A remained emergency paused after replica B resumed emergency pause"
    )
    assert not bool(app_a.is_emergency_paused_for("tenant_01")), (
        "Replica A remained paused for tenant_01 after resume on replica B"
    )
