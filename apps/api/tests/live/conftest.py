"""Pytest configuration and environment helpers for live test suite (Tasks 37.1-37.5)."""

from __future__ import annotations

import os

import pytest

# Every test in apps/api/tests/live/ is marked live so that root conftest.py permits outbound network when opt-in
pytestmark = pytest.mark.live


def check_agentpay_run_live_env() -> None:
    """Verify AGENTPAY_RUN_LIVE=1 is set in environment or skip cleanly (Req 28.4)."""
    if os.getenv("AGENTPAY_RUN_LIVE") != "1":
        pytest.skip("AGENTPAY_RUN_LIVE=1 not set in environment (opt-in live test suite)")


@pytest.fixture(autouse=True)
def check_agentpay_run_live() -> None:
    """Skip every test in apps/api/tests/live/ unless AGENTPAY_RUN_LIVE=1 (Req 28.4)."""
    check_agentpay_run_live_env()


def require_razorpay_live_env() -> tuple[str, str, str]:
    """Verify required Razorpay test credentials or skip naming the missing variable (Req 23.5)."""
    key_id = os.getenv("RAZORPAY_KEY_ID")
    key_secret = os.getenv("RAZORPAY_KEY_SECRET")
    webhook_secret = os.getenv("RAZORPAY_WEBHOOK_SECRET")

    if not key_id:
        pytest.skip("Missing required environment variable: RAZORPAY_KEY_ID")
    if not key_id.startswith("rzp_test_"):
        pytest.skip("RAZORPAY_KEY_ID must start with 'rzp_test_'")
    if "placeholder" in key_id.lower() or "example" in key_id.lower():
        pytest.skip("RAZORPAY_KEY_ID contains placeholder value")
    if not key_secret:
        pytest.skip("Missing required environment variable: RAZORPAY_KEY_SECRET")
    if not webhook_secret:
        pytest.skip("Missing required environment variable: RAZORPAY_WEBHOOK_SECRET")

    return key_id, key_secret, webhook_secret


def require_stripe_live_env() -> tuple[str, str]:
    """Verify required Stripe test credentials or skip naming the missing variable (Req 24.4, 28.1)."""
    api_key = os.getenv("STRIPE_API_KEY")
    webhook_secret = os.getenv("STRIPE_WEBHOOK_SECRET")

    if not api_key:
        pytest.skip("Missing required environment variable: STRIPE_API_KEY")
    if api_key.startswith(("sk_live_", "rk_live_")):
        pytest.skip("STRIPE_API_KEY with live prefix is prohibited in live test suite")
    if not api_key.startswith("sk_test_"):
        pytest.skip("STRIPE_API_KEY must start with 'sk_test_'")
    if "placeholder" in api_key.lower() or "example" in api_key.lower():
        pytest.skip("STRIPE_API_KEY contains placeholder value")
    if not webhook_secret:
        pytest.skip("Missing required environment variable: STRIPE_WEBHOOK_SECRET")

    return api_key, webhook_secret


def require_model_live_env() -> dict[str, str]:
    """Verify required model environment or skip naming missing variables (Req 27.1)."""
    ollama_url = (os.getenv("OLLAMA_BASE_URL") or "").strip()
    openrouter_key = (os.getenv("OPENROUTER_API_KEY") or "").strip() or (
        os.getenv("LLM_API_KEY") or ""
    ).strip()
    orcarouter_key = (os.getenv("ORCAROUTER_API_KEY") or "").strip()

    configured: dict[str, str] = {}
    if ollama_url:
        configured["ollama"] = ollama_url
    if (
        openrouter_key
        and openrouter_key.startswith("sk-or-v1-")
        and "placeholder" not in openrouter_key.lower()
    ):
        configured["openrouter"] = openrouter_key
    if (
        orcarouter_key
        and orcarouter_key.startswith("sk-")
        and "placeholder" not in orcarouter_key.lower()
    ):
        configured["orcarouter"] = orcarouter_key

    if not configured:
        pytest.skip(
            "No model provider configured: set OLLAMA_BASE_URL, OPENROUTER_API_KEY, or ORCAROUTER_API_KEY"
        )
    return configured
