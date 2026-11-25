"""Regression reproduction for Finding F-13 (Task 13.1).

Validates: Requirements 2.2, 2.3, 10.5, 10.6.
Issue: Trace ID takes whole traceparent string instead of 32-hex trace-id field,
and accepts malformed traceparents.
"""

from __future__ import annotations

import re

from agentpay.api.factory import create_app


def test_f13_traceparent_extracts_32_hex_trace_id() -> None:
    """F-13: Valid W3C traceparent must result in exact 32-hex trace ID in x-trace-id header."""
    app = create_app()
    w3c_header = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"

    response = app.handle_request("GET", "/api/v1/health", headers={"traceparent": w3c_header})
    trace_id = response.headers.get("x-trace-id")

    # UNMODIFIED: returns entire 55-char header "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
    # FIXED: extracts 32-hex trace ID "4bf92f3577b34da6a3ce929d0e0e4736"
    assert trace_id == "4bf92f3577b34da6a3ce929d0e0e4736", (
        f"Expected exact 32-hex trace ID, got: {trace_id}"
    )


def test_f13_malformed_traceparent_is_rejected_and_regenerated() -> None:
    """F-13: Malformed traceparent must be rejected and replaced with a valid 32-hex trace ID."""
    app = create_app()
    response = app.handle_request(
        "GET", "/api/v1/health", headers={"traceparent": "invalid-traceparent"}
    )
    trace_id = response.headers.get("x-trace-id")

    # UNMODIFIED: returns "invalid-traceparent"
    # FIXED: rejects malformed header and generates valid 32-hex trace ID
    assert trace_id is not None
    assert trace_id != "invalid-traceparent", (
        "Malformed traceparent was blindly adopted as trace ID"
    )
    assert re.fullmatch(r"^[0-9a-f]{32}$", trace_id) is not None, (
        f"Expected 32-hex trace ID, got: {trace_id}"
    )
