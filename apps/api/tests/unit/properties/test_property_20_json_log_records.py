"""Property 20: Structured log records round-trip as JSON (§46, Req 16.2).

Feature: JsonLogFormatter formats records with context IDs and extra attributes into valid single-line JSON.

Invariant: Every log line emitted by JsonLogFormatter MUST parse as valid JSON on a single line,
faithfully preserving context IDs and message content while redacting secrets.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime

from hypothesis import given, settings
from hypothesis import strategies as st

from agentpay.infrastructure.observability.json_log_formatter import (
    _STANDARD_LOGRECORD_ATTRS,
    JsonLogFormatter,
    bound_log_context,
)
from agentpay.infrastructure.observability.redaction import is_sensitive_key

_FORMATTER_TOP_LEVEL_KEYS = frozenset(
    {
        "ts",
        "level",
        "logger",
        "message",
        "trace_id",
        "request_id",
        "tenant_id",
        "action_id",
        "payment_id",
        "order_id",
        "exception",
        "asctime",
    }
)
_RESERVED_LOG_KEYS = _STANDARD_LOGRECORD_ATTRS | _FORMATTER_TOP_LEVEL_KEYS


@st.composite
def log_context_strategy(draw: st.DrawFn) -> dict[str, str | None]:
    return {
        "trace_id": draw(st.one_of(st.none(), st.from_regex(r"^[0-9a-f]{32}$"))),
        "request_id": draw(st.one_of(st.none(), st.from_regex(r"^req_[0-9a-z]{12}$"))),
        "tenant_id": draw(st.one_of(st.none(), st.from_regex(r"^tenant_[0-9a-z]{6}$"))),
        "action_id": draw(st.one_of(st.none(), st.from_regex(r"^act_[0-9a-z]{6}$"))),
        "payment_id": draw(st.one_of(st.none(), st.from_regex(r"^pay_[0-9a-z]{6}$"))),
        "order_id": draw(st.one_of(st.none(), st.from_regex(r"^ord_[0-9a-z]{6}$"))),
    }


@given(
    message=st.text(min_size=0, max_size=500),
    level=st.sampled_from(["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]),
    logger_name=st.sampled_from(
        ["agentpay.api", "agentpay.core", "agentpay.policy", "agentpay.audit"]
    ),
    ctx=log_context_strategy(),
    extra_data=st.dictionaries(
        st.text(min_size=1, max_size=12, alphabet="abcdefghijklmnopqrstuvwxyz_").filter(
            lambda k: k not in _RESERVED_LOG_KEYS
        ),
        st.one_of(
            st.integers(),
            st.floats(allow_nan=False, allow_infinity=False),
            st.text(max_size=50),
            st.booleans(),
        ),
        max_size=5,
    ),
)
@settings(max_examples=100)
def test_property_20_json_log_records_round_trip(
    message: str,
    level: str,
    logger_name: str,
    ctx: dict[str, str | None],
    extra_data: dict[str, object],
) -> None:
    formatter = JsonLogFormatter()
    logger = logging.getLogger(logger_name)
    level_no = getattr(logging, level)

    with bound_log_context(
        trace_id=ctx["trace_id"],
        request_id=ctx["request_id"],
        tenant_id=ctx["tenant_id"],
        action_id=ctx["action_id"],
        payment_id=ctx["payment_id"],
        order_id=ctx["order_id"],
    ):
        record = logger.makeRecord(
            name=logger_name,
            level=level_no,
            fn="test_fn",
            lno=42,
            msg=message,
            args=(),
            exc_info=None,
            extra=extra_data,
        )
        line = formatter.format(record)

    # 1. Output must be exactly one line
    assert "\n" not in line
    assert "\r" not in line

    # 2. Must parse cleanly as JSON
    parsed = json.loads(line)
    assert isinstance(parsed, dict)

    # 3. Standard fields present and valid
    assert parsed["level"] == level
    assert parsed["logger"] == logger_name
    assert "ts" in parsed
    # ts parses as ISO timestamp
    dt = datetime.fromisoformat(parsed["ts"])
    assert dt.tzinfo is not None

    # 4. Context IDs match bound values
    assert parsed.get("trace_id") == (ctx["trace_id"] or "")
    assert parsed.get("request_id") == (ctx["request_id"] or "")
    assert parsed.get("tenant_id") == (ctx["tenant_id"] or "")

    if ctx["action_id"]:
        assert parsed.get("action_id") == ctx["action_id"]
    else:
        assert "action_id" not in parsed

    if ctx["payment_id"]:
        assert parsed.get("payment_id") == ctx["payment_id"]
    else:
        assert "payment_id" not in parsed

    if ctx["order_id"]:
        assert parsed.get("order_id") == ctx["order_id"]
    else:
        assert "order_id" not in parsed

    # 5. Extras are preserved (if non-sensitive keys)
    for k, v in extra_data.items():
        if k not in parsed:
            continue
        # Non-sensitive keys match
        if not is_sensitive_key(k):
            assert parsed[k] == v
