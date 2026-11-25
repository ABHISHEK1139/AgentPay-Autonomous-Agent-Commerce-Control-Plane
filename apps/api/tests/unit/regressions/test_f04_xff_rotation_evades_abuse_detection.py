"""Regression reproduction for Finding F-04 (Task 8.1).

Validates: Requirements 2.2, 2.3, 6.1, 6.3, 6.5, F-04, ADR-0009.
Issue: _extract_client_ip trusts X-Forwarded-For from any caller, allowing
callers to rotate X-Forwarded-For and evade abuse detection.
"""

from __future__ import annotations

from agentpay.api.app import ApiTestClient
from agentpay.api.factory import create_app


def test_f04_xff_rotation_does_not_evade_abuse_detection() -> None:
    """F-04: Rotating X-Forwarded-For from an untrusted peer must not evade abuse detection."""
    app = create_app()
    client = ApiTestClient(app)

    # In unmodified code, sending 6 failed auth requests with rotating X-Forwarded-For
    # creates 6 distinct client_ip buckets in abuse_detector, each with 1 failure.
    for i in range(6):
        client.request(
            "POST",
            "/api/v1/actions",
            headers={
                "X-Forwarded-For": f"198.51.100.{i + 1}",
                "Authorization": "Bearer invalid_secret_token",
            },
            json_body={"action": "test"},
            auth=False,
        )

    assert app.abuse_detector is not None

    # UNMODIFIED: 6 separate IP entries exist, none reached failure threshold (5)
    # FIXED: Requests from untrusted peer (or default peer) map to one resolved IP bucket,
    # tripping the threshold at attempt 5.
    failures_by_ip = app.abuse_detector._auth_failures
    assert any(len(history) >= 5 for history in failures_by_ip.values()), (
        f"Rotating X-Forwarded-For evaded abuse detector: {dict(failures_by_ip)}"
    )
    assert len(failures_by_ip) == 1, (
        f"Expected single resolved IP bucket for untrusted peer, got {len(failures_by_ip)}: {dict(failures_by_ip)}"
    )
