"""Regression reproduction for Finding F-07 (Task 10.1).

Validates: Requirements 2.2, 2.3, 8.1, F-07, Design C6 CV-1.
Issue: Sandbox and production configurations fall back to in-memory repositories when database_url is absent.
"""

from __future__ import annotations

import pytest

from agentpay.config.config import (
    AppConfig,
    ConfigValidationError,
    Environment,
    PaymentProviderType,
)


def test_f07_sandbox_rejects_missing_database_url() -> None:
    """F-07: Sandbox and production must reject missing database_url with ConfigValidationError."""
    # UNMODIFIED: AppConfig instantiates without error, silently falling back to in-memory repos
    # FIXED: AppConfig.__post_init__ raises ConfigValidationError naming DATABASE_URL
    with pytest.raises((ConfigValidationError, ValueError), match=r"(?i)database_url"):
        AppConfig(
            environment=Environment.SANDBOX,
            payment_provider=PaymentProviderType.MOCK,
            database_url=None,
            generic_webhook_secret="sec_gen_12345678901234567890123456789012",
            razorpay_webhook_secret="sec_rzp_12345678901234567890123456789012",
            stripe_webhook_secret="sec_str_12345678901234567890123456789012",
            allow_unsafe_demo_seed=True,
        )
