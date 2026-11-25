"""Regression reproduction for Finding F-08 (Task 5.1).

Validates: Requirements 2.2, 2.3, 9.1, 9.2.
Issue: _processed_webhook_events is an unbounded in-memory set that grows without limit.
"""

from __future__ import annotations

from agentpay.api.factory import create_app


def test_f08_in_process_dedup_cache_is_bounded() -> None:
    """F-08 (ADR-0008): In-process webhook deduplication cache must enforce a strict maximum capacity bound."""
    app = create_app()

    # FIXED per ADR-0008: unbounded _processed_webhook_events set removed
    assert not hasattr(app, "_processed_webhook_events"), (
        "Unbounded _processed_webhook_events set must not exist"
    )

    # FIXED: Replaced by BoundedRecentKeys with max_size attribute
    assert hasattr(app, "webhook_dedup_cache"), "App must provide bounded webhook_dedup_cache"
    assert hasattr(app.webhook_dedup_cache, "max_size")
    assert app.webhook_dedup_cache.max_size <= 100_000
