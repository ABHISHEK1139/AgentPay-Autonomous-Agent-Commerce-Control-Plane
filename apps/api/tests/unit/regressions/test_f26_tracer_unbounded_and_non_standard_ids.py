"""Regression reproduction for Finding F-26 (Task 13.1).

Validates: Requirements 2.2, 2.3, 10.5, 16.
Issue: Tracer completed spans grow without bound, IDs have prefixes, and parent span is not restored.
"""

from __future__ import annotations

import re

from agentpay.infrastructure.observability.tracer import Tracer


def test_f26_tracer_restores_parent_span_on_exit() -> None:
    """F-26: Exiting a child span must restore _CURRENT_SPAN to the parent span."""
    tracer = Tracer()
    with tracer.start_span("parent") as parent:
        with tracer.start_span("child"):
            pass
        # UNMODIFIED: get_current_span() remains the child span, not restored to parent
        # FIXED: get_current_span() returns parent
        current = tracer.get_current_span()
        assert current == parent, (
            f"Parent span was not restored on child span exit: got {current}, expected {parent}"
        )


def test_f26_tracer_ids_are_w3c_hex_without_prefixes() -> None:
    """F-26: Trace and span IDs must be standard hex without trc_/spn_ prefixes."""
    tracer = Tracer()
    with tracer.start_span("test") as span:
        # UNMODIFIED: trace_id has "trc_" prefix and span_id has "spn_" prefix
        # FIXED: 32-hex trace_id and 16-hex span_id
        assert re.fullmatch(r"^[0-9a-f]{32}$", span.trace_id) is not None, (
            f"Expected 32-hex trace ID, got: {span.trace_id}"
        )
        assert re.fullmatch(r"^[0-9a-f]{16}$", span.span_id) is not None, (
            f"Expected 16-hex span ID, got: {span.span_id}"
        )


def test_f26_tracer_completed_spans_are_bounded_to_2048() -> None:
    """F-26: Completed spans in Tracer must be bounded to at most 2048."""
    tracer = Tracer()
    for i in range(2500):
        with tracer.start_span(f"span_{i}"):
            pass
    # UNMODIFIED: all 2500 spans are retained in memory
    # FIXED: ring buffer bounds completed spans to 2048
    assert len(tracer.list_spans()) <= 2048, (
        f"Expected at most 2048 completed spans, got {len(tracer.list_spans())}"
    )
