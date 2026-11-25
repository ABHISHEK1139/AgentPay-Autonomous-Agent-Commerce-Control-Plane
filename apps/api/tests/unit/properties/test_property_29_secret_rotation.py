"""Property 29: Webhook secret rotation window (Req 20.4).

RotatingSecret SHALL accept signatures computed with the current secret at all times.
Signatures computed with the previous secret SHALL be accepted if and only if
request_time < previous_valid_until.
Signatures computed with any third secret SHALL always be rejected.

Validates: Requirements 20.4, ADR-0008.
"""

from __future__ import annotations

import hashlib
import hmac
from datetime import UTC, datetime

from hypothesis import given
from hypothesis import strategies as st

from agentpay.application.ports.secret_port import RotatingSecret


@given(
    current_key=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789", min_size=8, max_size=20),
    prev_key=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789", min_size=8, max_size=20),
    third_key=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789", min_size=8, max_size=20),
    time_offset_seconds=st.integers(min_value=-10_000, max_value=10_000),
)
def test_property_29_secret_rotation_window(
    current_key: str,
    prev_key: str,
    third_key: str,
    time_offset_seconds: int,
) -> None:
    # Ensure keys are distinct
    current_secret = f"sec_curr_{current_key}"
    previous_secret = f"sec_prev_{prev_key}"
    unknown_secret = f"sec_third_{third_key}"

    valid_until = datetime(2026, 11, 22, 13, 0, 0, tzinfo=UTC)
    request_time = datetime.fromtimestamp(valid_until.timestamp() + time_offset_seconds, tz=UTC)

    rotating = RotatingSecret(
        current=current_secret,
        previous=previous_secret,
        previous_valid_until=valid_until,
    )

    payload = b"payload_bytes_for_secret_rotation_prop29"

    def calc_sig(sec: str) -> str:
        return hmac.new(sec.encode("utf-8"), payload, hashlib.sha256).hexdigest()

    sig_current = calc_sig(current_secret)
    sig_previous = calc_sig(previous_secret)
    sig_unknown = calc_sig(unknown_secret)

    # Invariant 1: Current secret is ALWAYS valid
    assert rotating.matches(sig_current, calc_sig, request_time) is True

    # Invariant 2: Previous secret is valid IF AND ONLY IF request_time < valid_until
    expected_prev_valid = request_time < valid_until
    assert rotating.matches(sig_previous, calc_sig, request_time) is expected_prev_valid

    # Invariant 3: Any other secret is NEVER valid
    assert rotating.matches(sig_unknown, calc_sig, request_time) is False
