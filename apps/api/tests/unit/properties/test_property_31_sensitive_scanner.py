"""Property 31: The sensitive-data scanner finds planted data (Req 22.3, 28.5).

*For any* JSON document with a planted secret (provider key prefixes, whsec_ values, bearer tokens),
a Luhn-valid card number, a CVV field, an email address, or a phone number at any position,
the Data_Validation_Suite scanner SHALL report it. *For any* document built only from synthetic
placeholder values, the scanner SHALL report nothing.
"""

from __future__ import annotations

import json
from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st

from data.sensitive_data_scanner import (
    SensitiveType,
    scan_json,
    scan_text,
)
from properties.strategies import (
    LIVE_CREDENTIAL_PREFIXES_REQ_28_3,
    TEST_MODE_CREDENTIAL_PREFIXES,
)

SAFE_KEYS = [
    "id",
    "object",
    "status",
    "created_at",
    "amount",
    "currency",
    "merchant_id",
    "order_id",
    "items",
    "description",
    "quantity",
    "unit_price",
    "brand",
    "last4",
    "exp_month",
    "exp_year",
    "category",
]

SAFE_VALUES = [
    "syn_order_123",
    "syn_pay_999",
    "completed",
    "pending",
    "EUR",
    "USD",
    "INR",
    "Electronics Item",
    "Standard Shipping",
    "syn_merchant_01",
    100,
    2500,
    149900,
    True,
    False,
    "2026-11-24T12:00:00Z",
    "4242",
    "1111",
    12,
    2028,
]


@st.composite
def clean_synthetic_doc(draw: st.DrawFn) -> dict[str, Any]:
    """Generates clean synthetic dictionaries containing zero sensitive patterns."""
    keys = draw(st.lists(st.sampled_from(SAFE_KEYS), min_size=3, max_size=8, unique=True))
    doc: dict[str, Any] = {}
    for k in keys:
        doc[k] = draw(st.sampled_from(SAFE_VALUES))
    return doc


def make_luhn_digits(draw: st.DrawFn, length: int = 16, prefix: str = "4") -> str:
    needed = length - 1 - len(prefix)
    middle = "".join(str(draw(st.integers(0, 9))) for _ in range(needed))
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
    return body + str(check)


@st.composite
def planted_secret_payload(draw: st.DrawFn) -> tuple[str, Any, SensitiveType]:
    """Generates a key, value, and expected SensitiveType for planting."""
    stype = draw(st.sampled_from(list(SensitiveType)))

    if stype == SensitiveType.PROVIDER_KEY:
        prefix = draw(
            st.sampled_from(LIVE_CREDENTIAL_PREFIXES_REQ_28_3 + TEST_MODE_CREDENTIAL_PREFIXES)
        )
        tail = draw(
            st.text(alphabet="0123456789abcdefghijklmnopqrstuvwxyz", min_size=16, max_size=24)
        )
        return "api_key", f"{prefix}{tail}", stype

    elif stype == SensitiveType.STRIPE_WEBHOOK_SECRET:
        tail = draw(
            st.text(alphabet="0123456789abcdefghijklmnopqrstuvwxyz", min_size=20, max_size=30)
        )
        return "webhook_secret", f"whsec_{tail}", stype

    elif stype == SensitiveType.BEARER_TOKEN:
        token = draw(
            st.text(
                alphabet="0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ._-",
                min_size=16,
                max_size=30,
            )
        )
        return "authorization", f"Bearer {token}", stype

    elif stype == SensitiveType.LUHN_CARD_NUMBER:
        card = make_luhn_digits(draw, 16, "4")
        return "card_pan", card, stype

    elif stype == SensitiveType.CVV_FIELD:
        code = f"{draw(st.integers(100, 9999)):03d}"
        key = draw(st.sampled_from(["cvv", "cvc", "card_cvv", "security_code"]))
        return key, code, stype

    elif stype == SensitiveType.EMAIL_ADDRESS:
        local = draw(
            st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789", min_size=4, max_size=10)
        )
        domain = draw(st.sampled_from(["example.com", "testcorp.io", "sample.org"]))
        return "contact_email", f"{local}@{domain}", stype

    else:  # SensitiveType.PHONE_NUMBER
        number = draw(st.integers(1000000000, 9999999999))
        return "phone_number", f"+1{number}", stype


@given(doc=clean_synthetic_doc())
@settings(max_examples=100)
def test_property_31_clean_document_produces_no_findings(doc: dict[str, Any]) -> None:
    """Verifies that clean synthetic data produces zero scanner findings."""
    text = json.dumps(doc)
    assert scan_text(text) == []
    assert scan_json(doc) == []


@given(
    doc=clean_synthetic_doc(),
    planted=planted_secret_payload(),
)
@settings(max_examples=100)
def test_property_31_planted_data_is_detected_with_exact_type(
    doc: dict[str, Any], planted: tuple[str, Any, SensitiveType]
) -> None:
    """Verifies that planted sensitive data is always reported with its exact pattern type."""
    key, val, expected_type = planted
    doc[key] = val

    text = json.dumps(doc)
    findings = scan_text(text)
    detected_types = {f.pattern_type for f in findings}

    assert expected_type in detected_types, (
        f"Expected to find {expected_type.value} in planted doc, but found: {detected_types}"
    )

    json_findings = scan_json(doc)
    json_detected_types = {f.pattern_type for f in json_findings}
    assert expected_type in json_detected_types, (
        f"Expected to find {expected_type.value} in scan_json(doc), but found: {json_detected_types}"
    )
