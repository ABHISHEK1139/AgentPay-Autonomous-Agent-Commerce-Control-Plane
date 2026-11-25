"""Regression reproduction for Finding F-05 (Task 9.1).

Validates: Requirements 2.2, 2.3, 7.1, 7.4, F-05.
Issue: X402Adapter defaults to publicly known dev signing secret and accepts forged tokens.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import inspect
import json
import time

from agentpay.adapters.protocols.x402 import X402Adapter
from agentpay.api.factory import create_app


def test_f05_x402_rejects_default_dev_secret_tokens() -> None:
    """F-05: Settlement tokens signed with default dev secret must be rejected."""
    # 1. Constructor must require explicit signing_secret without default dev fallback
    sig = inspect.signature(X402Adapter.__init__)
    param = sig.parameters.get("signing_secret")
    assert param is not None
    assert param.default is inspect.Parameter.empty, (
        f"X402Adapter must not have default signing secret, got {param.default!r}"
    )

    app = create_app()

    # 2. Forge a settlement token using the dev secret
    claims = {
        "x402_version": "1.0",
        "challenge_id": "chal_f05",
        "resource_uri": "https://api.example.com/data",
        "payee_id": "merchant_01",
        "amount_minor": 1500,
        "currency": "INR",
        "tx": "att_f05",
        "exp": int(time.time()) + 3600,
    }
    b64_claims = (
        base64.urlsafe_b64encode(json.dumps(claims, separators=(",", ":")).encode("utf-8"))
        .decode("utf-8")
        .rstrip("=")
    )
    payload_prefix = f"x402_{b64_claims}"
    signature = hmac.new(
        b"default_x402_signing_secret_dev",
        payload_prefix.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    forged_token = f"{payload_prefix}.{signature}"

    # UNMODIFIED: accepts forged token because default secret matches
    # FIXED: rejects token signed with dev secret or without configured secret
    assert app.x402_adapter.verify_settlement_token(forged_token) is False, (
        "Token signed with default dev secret was accepted by x402 adapter"
    )
