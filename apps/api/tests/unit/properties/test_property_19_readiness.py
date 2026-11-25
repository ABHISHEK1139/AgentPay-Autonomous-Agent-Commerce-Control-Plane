"""Property 19: Readiness is exact and leaks nothing.

For any combination of passing and failing readiness checks, including failures whose
exceptions contain connection strings or secrets, the Readiness_Endpoint SHALL return
200 exactly when every check passes. Otherwise it SHALL return 503 listing exactly the
failed check names, and the body SHALL contain none of the exception text.

Validates: Requirements 14.2, 14.3
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock

from hypothesis import given, settings
from hypothesis import strategies as st

from agentpay.adapters.in_memory.payment_repository import InMemoryIdempotencyStore
from agentpay.api.app import AgentPayApiApp
from agentpay.application.services.readiness_service import ReadinessService

CHECK_NAMES = [
    "database",
    "migrations",
    "shared_state",
    "payment_provider",
    "redis_cache",
    "kms_signer",
]

SENSITIVE_LEAKS = [
    "postgresql://admin:super_secret_password_1234@db.prod.internal:5432/agentpay",
    "sk_live_" + ("9" * 24),
    "rzp_live_secret_key_should_never_leak_in_readiness",
    "aws_secret_access_key=wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
    "Traceback (most recent call last): File 'server.py', line 42 in connect",
]


@settings(max_examples=100)
@given(
    # Strategy generates a dictionary mapping check_name -> (passes: bool, leak_text: str)
    checks_spec=st.dictionaries(
        keys=st.sampled_from(CHECK_NAMES),
        values=st.tuples(st.booleans(), st.sampled_from(SENSITIVE_LEAKS)),
        min_size=1,
        max_size=len(CHECK_NAMES),
    )
)
def test_property_19_readiness_exact_and_leaks_nothing(
    checks_spec: dict[str, tuple[bool, str]],
) -> None:
    expected_failed: list[str] = []
    custom_checks = {}

    for name, (passes, leak_str) in checks_spec.items():
        if passes:
            custom_checks[name] = lambda: True
        else:
            expected_failed.append(name)

            def _fail_with_leak(secret: str = leak_str) -> bool:
                raise RuntimeError(f"Connection failure: {secret}")

            custom_checks[name] = _fail_with_leak

    readiness_service = ReadinessService(custom_checks=custom_checks)
    app = AgentPayApiApp(
        orchestrator=MagicMock(),
        idempotency_store=InMemoryIdempotencyStore(),
        readiness_service=readiness_service,
    )

    status_code, body = app.handle_request("GET", "/api/v1/ready", headers={})
    body_serialized = json.dumps(body)

    if len(expected_failed) == 0:
        # Every check passed: exactly 200 READY
        assert status_code == 200
        assert body.get("status") == "READY"
        checks_dict = body.get("checks", {})
        assert set(checks_dict.keys()) == set(checks_spec.keys())
        for k in checks_spec:
            assert checks_dict.get(k) == "OK"
    else:
        # At least one failure: exactly 503 NOT_READY listing failed checks
        assert status_code == 503
        assert body.get("status") == "NOT_READY"
        failed_reported = body.get("failed_checks", [])
        assert set(failed_reported) == set(expected_failed)

    # In ALL cases: body must never contain any secret, connection string, or trace text
    for leak in SENSITIVE_LEAKS:
        assert leak not in body_serialized
