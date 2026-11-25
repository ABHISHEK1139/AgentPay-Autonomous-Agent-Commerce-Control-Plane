"""Regression reproduction for Finding F-06 (Task 10.1).

Validates: Requirements 2.2, 2.3, 8.2, F-06, Design C6 CV-2.
Issue: Production environment configuration accepts in-memory simulators without an explicit signal.
"""

from __future__ import annotations

import pytest

from agentpay.config.config import (
    AppConfig,
    ConfigValidationError,
    Environment,
    PaymentProviderType,
)


def test_f06_production_rejects_simulator_payment_provider() -> None:
    """F-06: Production environment must reject simulator payment providers with ConfigValidationError."""
    # UNMODIFIED: AppConfig instantiates without error, silently allowing mock/in-memory provider
    # FIXED: AppConfig.__post_init__ raises ConfigValidationError naming AGENTPAY_PAYMENT_PROVIDER
    with pytest.raises(
        (ConfigValidationError, ValueError), match=r"(?i)payment_provider|simulator"
    ):
        AppConfig(
            environment=Environment.PRODUCTION,
            payment_provider=PaymentProviderType.MOCK,
            database_url="sqlite:///:memory:",
            generic_webhook_secret="sec_gen_12345678901234567890123456789012",
            razorpay_webhook_secret="sec_rzp_12345678901234567890123456789012",
            stripe_webhook_secret="sec_str_12345678901234567890123456789012",
            cors_allowed_origins=("https://app.agentpay.com",),
            seed_demo_data=False,
        )
