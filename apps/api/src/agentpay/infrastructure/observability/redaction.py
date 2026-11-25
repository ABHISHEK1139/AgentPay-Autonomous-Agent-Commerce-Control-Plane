"""Observability Redaction Engine (§40, §46, Req 16.3, 28.1, ADR-0014).

Recursively sanitizes dictionary keys, list/tuple/set values, strings, and span attributes.
- Masks Luhn-valid 13 to 19 digit primary account numbers (PANs) at any depth.
- Masks inline secrets in arbitrary strings (Bearer/Basic auth, URL credentials,
  secret query parameters, and known provider key prefixes).
- Redacts keys matching sensitive patterns (*secret*, *password*, *token*, *auth*, card*, etc.).
- Protects safe keys (span_id, card_id, idempotency_key).
"""

from __future__ import annotations

import dataclasses
import re
from collections.abc import Mapping
from typing import Any, Final

# Card regex: matches 13 to 19 digits contiguous or grouped by spaces/hyphens
CARD_NUMBER_REGEX: Final[re.Pattern[str]] = re.compile(
    r"\b(?:\d{4}[ -]\d{4}[ -]\d{4}[ -]\d{1,7}|\d{4}[ -]\d{6}[ -]\d{4,5}|\d{13,19})\b"
)

# Inline secret patterns for arbitrary / non-sensitive string values (Req 28.1)
BEARER_TOKEN_REGEX: Final[re.Pattern[str]] = re.compile(r"Bearer\s+\S+", re.IGNORECASE)
BASIC_AUTH_REGEX: Final[re.Pattern[str]] = re.compile(r"Basic\s+\S+", re.IGNORECASE)
URL_CREDENTIALS_REGEX: Final[re.Pattern[str]] = re.compile(r"://[^:\s/?#]+:[^@\s/?#]+@")
QUERY_SECRET_REGEX: Final[re.Pattern[str]] = re.compile(
    r"([?&](?:api_key|apikey|token|secret|access_token|key)=)[^&\s'\"#]+",
    re.IGNORECASE,
)
KNOWN_SECRET_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    re.compile(r"sk-or-v1-[A-Za-z0-9_-]+"),
    re.compile(r"sk-orcarouter-[A-Za-z0-9_-]+"),
    re.compile(r"sk-[A-Za-z0-9_-]{20,}"),
    re.compile(r"sk_(?:test|live)_[A-Za-z0-9_-]+"),
    re.compile(r"rk_(?:test|live)_[A-Za-z0-9_-]+"),
    re.compile(r"rzp_(?:test|live)_[A-Za-z0-9_-]+"),
    re.compile(r"whsec_[A-Za-z0-9_-]+"),
)

EXACT_SENSITIVE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "authorization",
        "proxy_authorization",
        "x_api_key",
        "api_key",
        "apikey",
        "key",
        "dpop",
        "dpop_proof",
        "cvv",
        "cvc",
        "cvn",
        "cid",
        "pan",
        "ssn",
        "pin",
        "password",
        "passwd",
        "secret",
        "webhook_secret",
        "client_secret",
        "private_key",
        "secret_key",
        "signature",
        "stripe_signature",
        "x_razorpay_signature",
    }
)

SENSITIVE_SUBSTRINGS: Final[tuple[str, ...]] = (
    "secret",
    "password",
    "passwd",
    "token",
    "credential",
    "authorization",
    "auth",
    "cvv",
    "cvc",
    "dpop",
    "signature",
    "whsec",
    "api_key",
    "apikey",
    "private_key",
)

CARD_PREFIXES: Final[tuple[str, ...]] = (
    "card_number",
    "cardnumber",
    "card_no",
    "cardno",
    "card_exp",
    "card_cvv",
    "card_security_code",
    "cardholder",
    "card_details",
    "card_num",
)


def is_luhn_valid(digits: str) -> bool:
    """Verifies whether a numeric string satisfies the Luhn (mod-10) checksum (§40, Req 28.1)."""
    if not digits.isdigit() or not (13 <= len(digits) <= 19):
        return False
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def mask_card_numbers(text: str) -> str:
    """Replaces any Luhn-valid 13 to 19 digit sequences in text with [REDACTED]."""
    if not text or not isinstance(text, str):
        return text

    def _replace_match(match: re.Match[str]) -> str:
        matched_str = match.group(0)
        digits_only = re.sub(r"[ -]", "", matched_str)
        if is_luhn_valid(digits_only):
            return "[REDACTED]"
        return matched_str

    return CARD_NUMBER_REGEX.sub(_replace_match, text)


def sanitize_string(text: str) -> str:
    """Masks inline credentials, auth headers, secret URL parameters, known keys, and PANs."""
    if not text or not isinstance(text, str):
        return text

    sanitized = URL_CREDENTIALS_REGEX.sub("://[REDACTED]:[REDACTED]@", text)
    sanitized = QUERY_SECRET_REGEX.sub(r"\1[REDACTED]", sanitized)
    sanitized = BEARER_TOKEN_REGEX.sub("Bearer [REDACTED]", sanitized)
    sanitized = BASIC_AUTH_REGEX.sub("Basic [REDACTED]", sanitized)
    for pattern in KNOWN_SECRET_PATTERNS:
        sanitized = pattern.sub("[REDACTED]", sanitized)
    return mask_card_numbers(sanitized)


def is_sensitive_key(key: Any) -> bool:
    """Checks whether a dictionary or attribute key matches sensitive patterns (§40, Req 16.3)."""
    if not isinstance(key, str):
        return False

    k = key.strip().lower().replace("-", "_").replace(".", "_")

    # Safe exemptions: span_id, trace_id, idempotency_key, card_id
    if k in ("idempotency_key", "span_id", "trace_id", "card_id", "saved_cards", "brand"):
        return False

    if k in EXACT_SENSITIVE_KEYS:
        return True

    for sub in SENSITIVE_SUBSTRINGS:
        if sub in k:
            return True

    # Check PAN with word boundary protection (avoid false positives on 'span' or 'span_id')
    if k == "pan" or k.startswith("pan_") or k.endswith("_pan") or "_pan_" in k:
        return True

    # Check card fields (avoid false positives on 'card_id' or 'saved_cards')
    return any(k.startswith(p) or k == p for p in CARD_PREFIXES)


def redact(data: Any) -> Any:
    """Recursively redacts sensitive keys, inline secrets, and Luhn-valid card numbers.

    Pure function: never mutates input structures.
    """
    if isinstance(data, Mapping):
        result: dict[str, Any] = {}
        for k, v in data.items():
            if is_sensitive_key(k):
                result[str(k)] = "[REDACTED]"
            else:
                result[str(k)] = redact(v)
        return result

    if isinstance(data, list):
        return [redact(item) for item in data]

    if isinstance(data, tuple):
        return tuple(redact(item) for item in data)

    if isinstance(data, set):
        return {redact(item) for item in data}

    if isinstance(data, frozenset):
        return frozenset(redact(item) for item in data)

    if dataclasses.is_dataclass(data) and not isinstance(data, type):
        dc_result: dict[str, Any] = {}
        for field in dataclasses.fields(data):
            val = getattr(data, field.name)
            if is_sensitive_key(field.name):
                dc_result[field.name] = "[REDACTED]"
            else:
                dc_result[field.name] = redact(val)
        return dc_result

    if isinstance(data, BaseException):
        return sanitize_string(str(data))

    if isinstance(data, str):
        return sanitize_string(data)

    return data


__all__ = [
    "is_luhn_valid",
    "is_sensitive_key",
    "mask_card_numbers",
    "redact",
    "sanitize_string",
]
