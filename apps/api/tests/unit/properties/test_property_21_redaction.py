"""Property 21: Redaction removes every sensitive value (§40, Req 16.3, 28.1).

Feature: Recursive redaction masks sensitive keys and embedded Luhn-valid card numbers at any depth.

Invariant: No secret key or Luhn-valid card number may survive redaction, while safe fields,
timestamps, and entity IDs must remain intact.
"""

from __future__ import annotations

import copy

from hypothesis import given, settings
from hypothesis import strategies as st

from agentpay.infrastructure.observability.redaction import (
    is_luhn_valid,
    is_sensitive_key,
    redact,
)


def make_luhn_card(draw: st.DrawFn, length: int, prefix: str) -> str:
    needed = length - 1 - len(prefix)
    middle = "".join(str(draw(st.integers(min_value=0, max_value=9))) for _ in range(needed))
    body = prefix + middle
    total = 0
    for i, ch in enumerate(reversed(body)):
        d = int(ch)
        if i % 2 == 0:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    check = (10 - (total % 10)) % 10
    card = body + str(check)
    assert is_luhn_valid(card)
    return card


@st.composite
def luhn_card_strategy(draw: st.DrawFn) -> str:
    length = draw(st.integers(min_value=13, max_value=19))
    prefix = draw(st.sampled_from(["4", "51", "34", "37", "60", "65", "35"]))
    card = make_luhn_card(draw, length, prefix)
    separator = draw(st.sampled_from(["", "-", " "]))
    if separator and length >= 16:
        return f"{card[:4]}{separator}{card[4:8]}{separator}{card[8:12]}{separator}{card[12:]}"
    return card


SENSITIVE_KEY_NAMES = [
    "authorization",
    "x_api_key",
    "api_key",
    "password",
    "secret",
    "client_secret",
    "webhook_secret",
    "dpop_proof",
    "card_number",
    "card_cvv",
    "cvv",
    "cvc",
    "pan",
    "primary_account_number",
    "user_token",
]

SAFE_KEY_NAMES = [
    "action_id",
    "tenant_id",
    "payment_id",
    "order_id",
    "span_id",
    "trace_id",
    "idempotency_key",
    "card_id",
    "brand",
    "description",
    "created_at",
]


@st.composite
def sensitive_dict_strategy(draw: st.DrawFn) -> dict[str, object]:
    result: dict[str, object] = {}

    # Sensitive key with secret value
    sens_key = draw(st.sampled_from(SENSITIVE_KEY_NAMES))
    result[sens_key] = f"super_secret_value_{draw(st.integers(min_value=1000, max_value=9999))}"

    # Safe key with plain value
    safe_key = draw(st.sampled_from(SAFE_KEY_NAMES))
    result[safe_key] = f"safe_value_{draw(st.integers(min_value=1000, max_value=9999))}"

    # Safe key with embedded Luhn card
    card_str = draw(luhn_card_strategy())
    result["payment_details"] = f"Processed charge with card {card_str} successfully"

    # Safe timestamp (must not be redacted)
    result["timestamp"] = "2026-11-23T14:04:28.123456Z"

    # Nested list with sensitive sub-dictionary
    result["nested_list"] = [
        {"auth_token": "bearer_jwt_secret_token_123"},
        {"item_id": "item_99"},
        f"Refund to {card_str}",
    ]

    return result


@given(data=sensitive_dict_strategy())
@settings(max_examples=100)
def test_property_21_redaction_removes_every_sensitive_value(data: dict[str, object]) -> None:
    data_copy = copy.deepcopy(data)
    redacted = redact(data)

    # 1. Non-mutating contract: original data remains completely untouched
    assert data == data_copy

    # 2. Top-level sensitive key has been redacted
    for k in data:
        if is_sensitive_key(k):
            assert redacted[k] == "[REDACTED]"

    # 3. Safe keys retain their values
    for k in ("span_id", "trace_id", "idempotency_key", "card_id", "brand", "timestamp"):
        if k in data:
            assert redacted[k] == data[k]

    # 4. Embedded Luhn card numbers in strings are masked
    assert "[REDACTED]" in str(redacted["payment_details"])
    # Verify no 13-19 digit sequence in payment_details passes Luhn
    for word in str(redacted["payment_details"]).split():
        clean_word = word.replace("-", "").replace(" ", "")
        if clean_word.isdigit() and (13 <= len(clean_word) <= 19):
            assert not is_luhn_valid(clean_word)

    # 5. Nested list was redacted
    nested = redacted["nested_list"]
    assert isinstance(nested, list)
    assert nested[0]["auth_token"] == "[REDACTED]"
    assert nested[1]["item_id"] == "item_99"
    assert "[REDACTED]" in nested[2]
