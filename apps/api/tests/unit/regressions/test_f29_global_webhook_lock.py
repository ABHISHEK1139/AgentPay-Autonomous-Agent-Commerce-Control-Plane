"""Regression reproduction for Finding F-29 (Task 6.1).

Validates: Requirements 2.2, 2.3, 3.7, ADR-0008.
Issue: Process-wide _webhook_lock serializes all webhooks, risks timeouts, and fails cross-replica.
"""

from __future__ import annotations

from agentpay.api.factory import create_app


def test_f29_global_webhook_lock_is_eliminated() -> None:
    """F-29: The process-wide _webhook_lock must be removed in favor of relational database exclusion."""
    app = create_app()

    # UNMODIFIED: app._webhook_lock exists as a threading.Lock
    # FIXED: _webhook_lock removed; exclusion enforced solely via unique constraints on provider_webhook_events
    assert not hasattr(app, "_webhook_lock"), (
        "Global _webhook_lock must be eliminated from AgentPayApiApp"
    )
