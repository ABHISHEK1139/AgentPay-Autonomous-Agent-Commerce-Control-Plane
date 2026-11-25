# Feature: production-readiness-gap-closure, Property 12: traceparent parsing round-trips and rejects malformed input
"""Property 12: traceparent parsing round-trips and rejects malformed input (Req 10.5, 10.6, F-13).

Validates: Requirements 10.5, 10.6.
"""

from __future__ import annotations

import re
from unittest.mock import MagicMock

from hypothesis import given, settings
from hypothesis import strategies as st

from agentpay.adapters.in_memory.payment_repository import InMemoryIdempotencyStore
from agentpay.api.app import AgentPayApiApp
from agentpay.infrastructure.observability.trace_context import (
    TraceContext,
    format_traceparent,
    parse_traceparent,
)

_HEX = "0123456789abcdef"
_HEX32_PATTERN = re.compile(r"^[0-9a-f]{32}$")

_valid_version = st.text(alphabet=_HEX, min_size=2, max_size=2).filter(lambda v: v != "ff")
_valid_trace_id = st.text(alphabet=_HEX, min_size=32, max_size=32).filter(lambda t: t != "0" * 32)
_valid_parent_id = st.text(alphabet=_HEX, min_size=16, max_size=16).filter(lambda p: p != "0" * 16)
_valid_flags = st.text(alphabet=_HEX, min_size=2, max_size=2)

_malformed_traceparents = st.one_of(
    st.just(f"ff-{'1' * 32}-{'2' * 16}-01"),
    st.just(f"00-{'0' * 32}-{'2' * 16}-01"),
    st.just(f"00-{'1' * 32}-{'0' * 16}-01"),
    st.text(min_size=0, max_size=70).filter(lambda s: parse_traceparent(s) is None),
)


@settings(max_examples=100)
@given(
    version=_valid_version,
    trace_id=_valid_trace_id,
    parent_id=_valid_parent_id,
    flags=_valid_flags,
)
def test_property_12_valid_traceparent_round_trips_and_sets_response_trace_id(
    version: str,
    trace_id: str,
    parent_id: str,
    flags: str,
) -> None:
    ctx = TraceContext(version=version, trace_id=trace_id, parent_id=parent_id, trace_flags=flags)
    header = format_traceparent(ctx)
    parsed = parse_traceparent(header)
    assert parsed == ctx

    app = AgentPayApiApp(
        orchestrator=MagicMock(),
        idempotency_store=InMemoryIdempotencyStore(),
    )
    resp = app.handle_request("GET", "/api/v1/health", {"traceparent": header})
    assert resp.status_code == 200
    assert resp.headers.get("x-trace-id") == trace_id


@settings(max_examples=100)
@given(bad_header=_malformed_traceparents)
def test_property_12_malformed_traceparent_rejected_and_regenerates_trace_id(
    bad_header: str,
) -> None:
    assert parse_traceparent(bad_header) is None

    app = AgentPayApiApp(
        orchestrator=MagicMock(),
        idempotency_store=InMemoryIdempotencyStore(),
    )
    resp = app.handle_request("GET", "/api/v1/health", {"traceparent": bad_header})
    assert resp.status_code == 200
    resp_trace_id = resp.headers.get("x-trace-id", "")
    if bad_header:
        assert _HEX32_PATTERN.fullmatch(resp_trace_id)
        assert resp_trace_id != "0" * 32
