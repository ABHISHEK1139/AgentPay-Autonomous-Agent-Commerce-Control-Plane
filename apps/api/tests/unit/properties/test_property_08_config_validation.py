# Feature: production-readiness-gap-closure, Property 8: Configuration fails closed without leaking secrets
"""Property 8: Configuration fails closed without leaking secrets (CV-1..CV-9).

Validates: Requirements 1.5, 5.2, 5.4, 7.2, 8.1, 8.2, 8.3, 8.5, 12.9, 24.5.
"""

from __future__ import annotations

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from agentpay.config.config import (
    AppConfig,
    ConfigValidationError,
    Environment,
    LivePaymentDisabledError,
    PaymentProviderType,
    is_placeholder_secret,
)

_secret_suffix = st.text(
    alphabet="abcdefghijkmnpqrstuvwxyz123456789", min_size=20, max_size=28
).filter(lambda s: not is_placeholder_secret(s))
_prod_like_env = st.sampled_from([Environment.SANDBOX, Environment.PRODUCTION])
_all_env = st.sampled_from(list(Environment))


def _valid_prod_like_kwargs(env: Environment, suffix: str) -> dict[str, object]:
    return {
        "environment": env,
        "payment_provider": PaymentProviderType.RAZORPAY_SANDBOX,
        "database_url": "sqlite:///:memory:",
        "seed_demo_data": False,
        "razorpay_key_id": f"rzp_test_{suffix[:12]}",
        "razorpay_key_secret": f"rzp_sec_{suffix}",
        "razorpay_webhook_secret": f"whsec_rzp_{suffix}",
        "stripe_webhook_secret": f"whsec_stripe_{suffix}",
        "generic_webhook_secret": f"whsec_generic_{suffix}",
        "x402_signing_secret": f"x402_secret_material_{suffix}",
        "cors_allowed_origins": ("https://control.agentpay.internal",),
    }


@settings(max_examples=100)
@given(
    env=_prod_like_env,
    any_env=_all_env,
    suffix=_secret_suffix,
    rule=st.sampled_from(["CV-1", "CV-2", "CV-3", "CV-4", "CV-5", "CV-7", "CV-8", "CV-9"]),
)
def test_property_08_config_fails_closed_without_leaking_secrets(
    env: Environment,
    any_env: Environment,
    suffix: str,
    rule: str,
) -> None:
    kwargs = _valid_prod_like_kwargs(env, suffix)
    secret_values = [
        f"rzp_sec_{suffix}",
        f"whsec_rzp_{suffix}",
        f"whsec_stripe_{suffix}",
        f"whsec_generic_{suffix}",
        f"x402_secret_material_{suffix}",
    ]

    if rule == "CV-1":
        kwargs["database_url"] = None
        expected_exc: type[Exception] = ConfigValidationError
        expected_var = "DATABASE_URL"
    elif rule == "CV-2":
        kwargs["environment"] = Environment.PRODUCTION
        kwargs["payment_provider"] = PaymentProviderType.MOCK
        expected_exc = ConfigValidationError
        expected_var = "AGENTPAY_PAYMENT_PROVIDER"
    elif rule == "CV-3":
        kwargs["payment_provider"] = PaymentProviderType.STRIPE_TEST_MODE
        kwargs["stripe_api_key"] = f"pk_test_wrong_{suffix}"
        secret_values.append(str(kwargs["stripe_api_key"]))
        expected_exc = ConfigValidationError
        expected_var = "STRIPE_API_KEY"
    elif rule == "CV-4":
        kwargs["environment"] = any_env
        kwargs["seed_demo_data"] = False
        kwargs["stripe_api_key"] = f"sk_live_{suffix}"
        secret_values.append(str(kwargs["stripe_api_key"]))
        expected_exc = LivePaymentDisabledError
        expected_var = "STRIPE_API_KEY"
    elif rule == "CV-5":
        dup = f"whsec_shared_{suffix}"
        kwargs["razorpay_webhook_secret"] = dup
        kwargs["stripe_webhook_secret"] = dup
        secret_values.append(dup)
        expected_exc = ConfigValidationError
        expected_var = "RAZORPAY_WEBHOOK_SECRET"
    elif rule == "CV-7":
        kwargs["x402_signing_secret"] = suffix[:12]  # < 32 bytes
        secret_values.append(suffix[:12])
        expected_exc = ConfigValidationError
        expected_var = "AGENTPAY_X402_SIGNING_SECRET"
    elif rule == "CV-8":
        kwargs["environment"] = Environment.PRODUCTION
        kwargs["api_key_auth_enabled"] = True
        kwargs["allow_api_keys_in_production"] = False
        expected_exc = ConfigValidationError
        expected_var = "AGENTPAY_ALLOW_API_KEYS_IN_PRODUCTION"
    else:  # CV-9
        kwargs["environment"] = any_env
        kwargs["seed_demo_data"] = False
        kwargs["live_payments_enabled"] = True
        expected_exc = LivePaymentDisabledError
        expected_var = "Live payments"

    with pytest.raises(expected_exc) as exc_info:
        AppConfig(**kwargs)  # type: ignore[arg-type]

    msg = str(exc_info.value)
    assert expected_var in msg
    for secret in secret_values:
        assert secret not in msg, f"Secret '{secret}' leaked in ConfigValidationError: {msg}"
