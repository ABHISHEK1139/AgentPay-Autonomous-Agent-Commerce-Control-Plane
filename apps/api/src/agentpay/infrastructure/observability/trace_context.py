"""W3C Trace Context parsing, validation, and generation (Req 10.5, 10.6, ADR-0014, F-13)."""

from __future__ import annotations

import re
import secrets
from dataclasses import dataclass
from typing import Final

from agentpay.security.ssrf import inject_traceparent_header

# W3C traceparent grammar: version(2hex)-traceid(32hex)-parentid(16hex)-traceflags(2hex)
TRACEPARENT_REGEX: Final[re.Pattern[str]] = re.compile(
    r"^([0-9a-f]{2})-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})$",
    re.IGNORECASE,
)
HEX32_REGEX: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{32}$", re.IGNORECASE)
HEX16_REGEX: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{16}$", re.IGNORECASE)

ALL_ZEROS_32: Final[str] = "0" * 32
ALL_ZEROS_16: Final[str] = "0" * 16


@dataclass(frozen=True, slots=True)
class TraceContext:
    version: str
    trace_id: str
    parent_id: str
    trace_flags: str


def parse_traceparent(header_value: str | None) -> TraceContext | None:
    """Parse and strictly validate a W3C traceparent header value.

    Returns TraceContext or None on malformed, forbidden, or all-zero inputs.
    """
    if not header_value or not isinstance(header_value, str):
        return None

    cleaned = header_value.strip().lower()
    match = TRACEPARENT_REGEX.fullmatch(cleaned)
    if not match:
        return None

    version, trace_id, parent_id, flags = match.groups()

    # W3C spec: version 'ff' is forbidden
    if version == "ff":
        return None

    # W3C spec: trace_id and parent_id cannot be all zeros
    if trace_id == ALL_ZEROS_32 or parent_id == ALL_ZEROS_16:
        return None

    return TraceContext(
        version=version,
        trace_id=trace_id,
        parent_id=parent_id,
        trace_flags=flags,
    )


def format_traceparent(ctx: TraceContext) -> str:
    """Format a TraceContext into a canonical W3C traceparent header."""
    return f"{ctx.version}-{ctx.trace_id}-{ctx.parent_id}-{ctx.trace_flags}"


def generate_trace_id() -> str:
    """Generate a standard W3C 32-hex character trace ID."""
    return secrets.token_hex(16)


def generate_span_id() -> str:
    """Generate a standard W3C 16-hex character span ID."""
    return secrets.token_hex(8)


__all__ = [
    "TraceContext",
    "format_traceparent",
    "generate_span_id",
    "generate_trace_id",
    "inject_traceparent_header",
    "parse_traceparent",
]
