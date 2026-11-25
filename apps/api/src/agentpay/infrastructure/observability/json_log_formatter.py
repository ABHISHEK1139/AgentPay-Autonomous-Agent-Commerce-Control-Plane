"""Structured JSON Log Formatter with context variable binding and redaction (§46, Req 16.2, 16.3).

Emits single-line JSON records containing:
- ts (ISO 8601 UTC timestamp)
- level (INFO, WARNING, ERROR, etc.)
- logger (logger name)
- message (log message with sensitive data redacted)
- trace_id, request_id, tenant_id (from active request context)
- action_id, payment_id, order_id (when bound in lifecycle)
"""

from __future__ import annotations

import contextlib
import json
import logging
from collections.abc import Generator
from contextvars import ContextVar, Token
from datetime import UTC, datetime
from typing import Any, Final

from agentpay.infrastructure.observability.redaction import redact

_CURRENT_TRACE_ID: Final[ContextVar[str | None]] = ContextVar("log_trace_id", default=None)
_CURRENT_REQUEST_ID: Final[ContextVar[str | None]] = ContextVar("log_request_id", default=None)
_CURRENT_TENANT_ID: Final[ContextVar[str | None]] = ContextVar("log_tenant_id", default=None)
_CURRENT_ACTION_ID: Final[ContextVar[str | None]] = ContextVar("log_action_id", default=None)
_CURRENT_PAYMENT_ID: Final[ContextVar[str | None]] = ContextVar("log_payment_id", default=None)
_CURRENT_ORDER_ID: Final[ContextVar[str | None]] = ContextVar("log_order_id", default=None)

_STANDARD_LOGRECORD_ATTRS: Final[frozenset[str]] = frozenset(
    {
        "name",
        "msg",
        "args",
        "levelname",
        "levelno",
        "pathname",
        "filename",
        "module",
        "exc_info",
        "exc_text",
        "stack_info",
        "lineno",
        "funcName",
        "created",
        "msecs",
        "relativeCreated",
        "thread",
        "threadName",
        "processName",
        "process",
        "taskName",
        "message",
    }
)


def get_current_trace_id() -> str | None:
    """Returns the currently bound trace ID from context variables or active tracer."""
    tid = _CURRENT_TRACE_ID.get()
    if tid:
        return tid
    try:
        from agentpay.infrastructure.observability.tracer import (
            _CURRENT_TRACE_ID as TRACER_TID,
        )

        return TRACER_TID.get()
    except Exception:
        return None


def set_log_trace_id(val: str | None) -> None:
    _CURRENT_TRACE_ID.set(val)


def set_log_request_id(val: str | None) -> None:
    _CURRENT_REQUEST_ID.set(val)


def set_log_tenant_id(val: str | None) -> None:
    _CURRENT_TENANT_ID.set(val)


def set_log_action_id(val: str | None) -> None:
    _CURRENT_ACTION_ID.set(val)


def set_log_payment_id(val: str | None) -> None:
    _CURRENT_PAYMENT_ID.set(val)


def set_log_order_id(val: str | None) -> None:
    _CURRENT_ORDER_ID.set(val)


def clear_log_context() -> None:
    """Clears all logging context variables."""
    _CURRENT_TRACE_ID.set(None)
    _CURRENT_REQUEST_ID.set(None)
    _CURRENT_TENANT_ID.set(None)
    _CURRENT_ACTION_ID.set(None)
    _CURRENT_PAYMENT_ID.set(None)
    _CURRENT_ORDER_ID.set(None)


@contextlib.contextmanager
def bound_log_context(
    *,
    trace_id: str | None = None,
    request_id: str | None = None,
    tenant_id: str | None = None,
    action_id: str | None = None,
    payment_id: str | None = None,
    order_id: str | None = None,
) -> Generator[None, None, None]:
    """Context manager to bind context variables and restore them cleanly on exit."""
    tokens: list[tuple[ContextVar[str | None], Token[str | None]]] = []
    if trace_id is not None:
        tokens.append((_CURRENT_TRACE_ID, _CURRENT_TRACE_ID.set(trace_id)))
    if request_id is not None:
        tokens.append((_CURRENT_REQUEST_ID, _CURRENT_REQUEST_ID.set(request_id)))
    if tenant_id is not None:
        tokens.append((_CURRENT_TENANT_ID, _CURRENT_TENANT_ID.set(tenant_id)))
    if action_id is not None:
        tokens.append((_CURRENT_ACTION_ID, _CURRENT_ACTION_ID.set(action_id)))
    if payment_id is not None:
        tokens.append((_CURRENT_PAYMENT_ID, _CURRENT_PAYMENT_ID.set(payment_id)))
    if order_id is not None:
        tokens.append((_CURRENT_ORDER_ID, _CURRENT_ORDER_ID.set(order_id)))

    try:
        yield
    finally:
        for cvar, token in reversed(tokens):
            cvar.reset(token)


class JsonLogFormatter(logging.Formatter):
    """Structured JSON formatter with automatic redaction of sensitive values (Req 16.2, 16.3)."""

    def format(self, record: logging.LogRecord) -> str:
        # 1. Base log record payload
        ts_str = datetime.fromtimestamp(record.created, tz=UTC).isoformat()
        entry: dict[str, Any] = {
            "ts": ts_str,
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "trace_id": _CURRENT_TRACE_ID.get() or getattr(record, "trace_id", "") or "",
            "request_id": _CURRENT_REQUEST_ID.get() or getattr(record, "request_id", "") or "",
            "tenant_id": _CURRENT_TENANT_ID.get() or getattr(record, "tenant_id", "") or "",
        }

        # 2. Add optional lifecycle IDs if bound or attached to record
        action_id = _CURRENT_ACTION_ID.get() or getattr(record, "action_id", None)
        if action_id:
            entry["action_id"] = action_id

        payment_id = _CURRENT_PAYMENT_ID.get() or getattr(record, "payment_id", None)
        if payment_id:
            entry["payment_id"] = payment_id

        order_id = _CURRENT_ORDER_ID.get() or getattr(record, "order_id", None)
        if order_id:
            entry["order_id"] = order_id

        # 3. Include any extra attributes attached to the LogRecord
        for key, val in record.__dict__.items():
            if key not in _STANDARD_LOGRECORD_ATTRS and key not in entry:
                entry[key] = val

        # 4. If exception info present, format it
        if record.exc_info and not record.exc_text:
            record.exc_text = self.formatException(record.exc_info)
        if record.exc_text:
            entry["exception"] = record.exc_text

        # 5. Deeply redact entire structure before JSON serialization
        redacted_entry = redact(entry)
        return json.dumps(redacted_entry, ensure_ascii=False)


__all__ = [
    "JsonLogFormatter",
    "bound_log_context",
    "clear_log_context",
    "get_current_trace_id",
    "set_log_action_id",
    "set_log_order_id",
    "set_log_payment_id",
    "set_log_request_id",
    "set_log_tenant_id",
    "set_log_trace_id",
]
