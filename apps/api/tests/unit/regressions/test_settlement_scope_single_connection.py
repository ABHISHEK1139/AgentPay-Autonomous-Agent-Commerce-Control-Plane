"""Settlement reads must not need a second pooled connection while holding the writer lock.

Found by ``tests/adversarial/stress_test_m2_durable_webhooks.py`` probe 4 on 2026-12-01: during a
burst of duplicate webhooks on SQLite, the settling thread held ``BEGIN IMMEDIATE`` and then looked
up the provider mapping through the application's session factory. The other deliveries held every
pooled connection while waiting on the writer lock, so the lookup waited for a connection until
SQLite's busy timeout failed those deliveries with HTTP 500.
"""

from __future__ import annotations

from pathlib import Path

from sqlalchemy.orm import Session

from agentpay.api.factory import create_app


def test_scoped_reconciler_reads_mappings_inside_the_settlement_transaction(
    tmp_path: Path,
) -> None:
    app = create_app(database_url=f"sqlite:///{tmp_path / 'scope.db'}", seed_demo_data=True)
    reconciler = app.reconciler
    original = reconciler._provider_mapping_repo
    assert original is not None

    with reconciler._settlement_scope("tenant_01", "att_missing") as scoped:
        mapping_repo = scoped._provider_mapping_repo
        payment_repo = scoped._repo
        assert mapping_repo is not None and mapping_repo is not original
        # Both repositories are bound to the one settlement Session, not a session factory.
        mapping_session = getattr(mapping_repo, "_session_or_factory", None)
        assert isinstance(mapping_session, Session)
        assert mapping_session is getattr(payment_repo, "_session_or_factory", None)
        assert mapping_repo.find_by_attempt_id("tenant_01", "att_missing") is None
