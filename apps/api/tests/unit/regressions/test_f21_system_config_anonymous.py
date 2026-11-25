"""Regression reproduction for Finding F-21 (Task 11.1).

Validates: Requirements 2.2, 2.3, 10.1, F-21, ADR-0013.
Issue: GET /api/v1/system/config is served before authentication to anonymous callers.
"""

from __future__ import annotations

from agentpay.api.factory import create_app


def test_f21_system_config_requires_authentication() -> None:
    """F-21: Anonymous GET /api/v1/system/config must be rejected with 401 UNAUTHENTICATED."""
    app = create_app()

    # Anonymous request without Authorization or X-API-Key
    status_code, body = app.handle_request("GET", "/api/v1/system/config", headers={})

    # UNMODIFIED: Returns 200 OK and exposes system config summary
    # FIXED: Returns 401 UNAUTHENTICATED
    assert status_code == 401, (
        f"Expected 401 UNAUTHENTICATED for anonymous /system/config, got {status_code}: {body}"
    )
    assert body.get("error", {}).get("code") == "UNAUTHENTICATED"
