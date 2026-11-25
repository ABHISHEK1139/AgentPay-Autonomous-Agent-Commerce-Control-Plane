"""Property 34: Stripe idempotency keys are bounded and anonymous (Requirement 24.2).

# Feature: production-readiness-gap-closure, Property 34: Stripe idempotency keys are bounded and anonymous
Validates: Requirements 24.2

Specification:
For any tenant ID and AgentPay idempotency key, including long and non-ASCII values,
the derived Stripe Idempotency-Key SHALL be ASCII, at most 255 characters long,
deterministic for the same inputs, distinct for distinct inputs, and SHALL not
contain either input as a substring.
"""

from __future__ import annotations

import hashlib
import string

from hypothesis import given, settings
from hypothesis import strategies as st

from agentpay.adapters.stripe_test_mode_provider import derive_stripe_idempotency_key
from properties.strategies import distinct_tenant_pairs, tenant_ids

_HEX_DIGITS = set("0123456789abcdef")
_AGENTPAY_PREFIX = "agentpay-"


@st.composite
def arbitrary_unicode_keys(draw: st.DrawFn) -> str:
    """Arbitrary Unicode strings including empty, symbols, emojis, CJK, and control chars."""
    return draw(st.text(min_size=0, max_size=500))


@st.composite
def very_long_strings(draw: st.DrawFn) -> str:
    """Very long strings (1,000 to 5,000 characters) to stress length-bounding."""
    return draw(st.text(min_size=1000, max_size=5000))


@st.composite
def realistic_identities(draw: st.DrawFn) -> str:
    """Realistic tenant, agent, or principal IDs that must remain anonymous."""
    prefix = draw(st.sampled_from(["tenant", "user", "agent", "corp", "acme"]))
    tail = draw(st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789_-", min_size=4, max_size=20))
    domain = draw(st.sampled_from(["", "@example.com", "@company.internal"]))
    return f"{prefix}_{tail}{domain}"


@st.composite
def realistic_idempotency_keys(draw: st.DrawFn) -> str:
    """Realistic idempotency keys: UUIDs, prefixed tokens, or ACP hashes."""
    kind = draw(st.sampled_from(["uuid", "prefixed", "raw_hash"]))
    if kind == "uuid":
        return str(draw(st.uuids()))
    elif kind == "prefixed":
        tail = draw(
            st.text(alphabet=string.ascii_lowercase + string.digits, min_size=8, max_size=32)
        )
        return f"idem_{tail}"
    else:
        return draw(st.text(alphabet="0123456789abcdef", min_size=32, max_size=64))


# ---------------------------------------------------------------------------
# Property 34.1: Bounded Length and ASCII Encoding
# ---------------------------------------------------------------------------


@given(tenant_id=arbitrary_unicode_keys(), idempotency_key=arbitrary_unicode_keys())
@settings(max_examples=100)
def test_property_34_bounded_length_and_ascii(tenant_id: str, idempotency_key: str) -> None:
    # Feature: production-readiness-gap-closure, Property 34: Stripe idempotency keys are bounded and anonymous
    derived = derive_stripe_idempotency_key(tenant_id, idempotency_key)

    assert isinstance(derived, str)
    assert derived.isascii()
    assert len(derived) <= 255
    # Strict invariance: "agentpay-" (9) + SHA-256 hex (64) == 73 characters
    assert len(derived) == 73
    assert derived.startswith(_AGENTPAY_PREFIX)
    # Trailing 64 characters must be valid lowercase hex
    hex_part = derived[len(_AGENTPAY_PREFIX) :]
    assert len(hex_part) == 64
    assert set(hex_part).issubset(_HEX_DIGITS)


@given(tenant_id=very_long_strings(), idempotency_key=very_long_strings())
@settings(max_examples=50)
def test_property_34_very_long_inputs_remain_strictly_bounded(
    tenant_id: str, idempotency_key: str
) -> None:
    # Feature: production-readiness-gap-closure, Property 34: Stripe idempotency keys are bounded and anonymous
    derived = derive_stripe_idempotency_key(tenant_id, idempotency_key)
    assert len(derived) == 73
    assert len(derived) <= 255
    assert derived.isascii()


# ---------------------------------------------------------------------------
# Property 34.2: Determinism
# ---------------------------------------------------------------------------


@given(tenant_id=arbitrary_unicode_keys(), idempotency_key=arbitrary_unicode_keys())
@settings(max_examples=100)
def test_property_34_determinism(tenant_id: str, idempotency_key: str) -> None:
    # Feature: production-readiness-gap-closure, Property 34: Stripe idempotency keys are bounded and anonymous
    k1 = derive_stripe_idempotency_key(tenant_id, idempotency_key)
    k2 = derive_stripe_idempotency_key(tenant_id, idempotency_key)
    k3 = derive_stripe_idempotency_key(tenant_id, idempotency_key)
    assert k1 == k2 == k3


# ---------------------------------------------------------------------------
# Property 34.3: Anonymity (Zero Plaintext Leakage)
# ---------------------------------------------------------------------------


@given(tenant_id=realistic_identities(), idempotency_key=realistic_idempotency_keys())
@settings(max_examples=100)
def test_property_34_anonymity_realistic_data(tenant_id: str, idempotency_key: str) -> None:
    """Verifies that realistic tenant IDs, emails, PII, and keys never appear as substrings."""
    # Feature: production-readiness-gap-closure, Property 34: Stripe idempotency keys are bounded and anonymous
    derived = derive_stripe_idempotency_key(tenant_id, idempotency_key)

    assert tenant_id not in derived, (
        f"Tenant identity '{tenant_id}' leaked into derived key '{derived}'"
    )
    assert idempotency_key not in derived, (
        f"Idempotency key '{idempotency_key}' leaked into derived key '{derived}'"
    )


@given(tenant_id=arbitrary_unicode_keys(), idempotency_key=arbitrary_unicode_keys())
@settings(max_examples=100)
def test_property_34_anonymity_arbitrary_inputs(tenant_id: str, idempotency_key: str) -> None:
    """Verifies anonymity for arbitrary strings that are not trivial substrings of the fixed prefix."""
    # Feature: production-readiness-gap-closure, Property 34: Stripe idempotency keys are bounded and anonymous
    derived = derive_stripe_idempotency_key(tenant_id, idempotency_key)

    for val in (tenant_id, idempotency_key):
        # Ignore empty or tiny strings (1-3 chars) that may match by random chance,
        # and ignore substrings of the fixed prefix "agentpay-"
        if (
            len(val) >= 4
            and val not in _AGENTPAY_PREFIX
            and (not set(val).issubset(_HEX_DIGITS) or len(val) >= 8)
        ):
            assert val not in derived


# ---------------------------------------------------------------------------
# Property 34.4: Collision Resistance & Distinctness
# ---------------------------------------------------------------------------


@given(tenant_id=tenant_ids(), k1=realistic_idempotency_keys(), k2=realistic_idempotency_keys())
@settings(max_examples=100)
def test_property_34_distinct_keys_same_tenant_produce_distinct_derived_keys(
    tenant_id: str, k1: str, k2: str
) -> None:
    # Feature: production-readiness-gap-closure, Property 34: Stripe idempotency keys are bounded and anonymous
    if k1 != k2:
        d1 = derive_stripe_idempotency_key(tenant_id, k1)
        d2 = derive_stripe_idempotency_key(tenant_id, k2)
        assert d1 != d2


@given(tenants=distinct_tenant_pairs(), key=realistic_idempotency_keys())
@settings(max_examples=100)
def test_property_34_distinct_tenants_same_key_produce_distinct_derived_keys(
    tenants: tuple[str, str], key: str
) -> None:
    # Feature: production-readiness-gap-closure, Property 34: Stripe idempotency keys are bounded and anonymous
    t1, t2 = tenants
    d1 = derive_stripe_idempotency_key(t1, key)
    d2 = derive_stripe_idempotency_key(t2, key)
    assert d1 != d2


@given(
    tenants=distinct_tenant_pairs(),
    k1=realistic_idempotency_keys(),
    k2=realistic_idempotency_keys(),
)
@settings(max_examples=100)
def test_property_34_distinct_tenants_and_keys_produce_distinct_derived_keys(
    tenants: tuple[str, str], k1: str, k2: str
) -> None:
    # Feature: production-readiness-gap-closure, Property 34: Stripe idempotency keys are bounded and anonymous
    t1, t2 = tenants
    d1 = derive_stripe_idempotency_key(t1, k1)
    d2 = derive_stripe_idempotency_key(t2, k2)
    assert d1 != d2


@given(
    t1=arbitrary_unicode_keys(),
    k1=arbitrary_unicode_keys(),
    t2=arbitrary_unicode_keys(),
    k2=arbitrary_unicode_keys(),
)
@settings(max_examples=100)
def test_property_34_distinct_concatenations_produce_distinct_derived_keys(
    t1: str, k1: str, t2: str, k2: str
) -> None:
    # Feature: production-readiness-gap-closure, Property 34: Stripe idempotency keys are bounded and anonymous
    if f"{t1}:{k1}" != f"{t2}:{k2}":
        d1 = derive_stripe_idempotency_key(t1, k1)
        d2 = derive_stripe_idempotency_key(t2, k2)
        assert d1 != d2


# ---------------------------------------------------------------------------
# Property 34.5: Known Vectors and Extreme Edge Cases
# ---------------------------------------------------------------------------


def test_property_34_known_vector() -> None:
    """Exact test vector check matching standard SHA-256 calculation."""
    # Feature: production-readiness-gap-closure, Property 34: Stripe idempotency keys are bounded and anonymous
    tenant = "tenant_sample_01"
    key = "idem_sample_42"
    expected_digest = hashlib.sha256(b"tenant_sample_01:idem_sample_42").hexdigest()
    expected_key = f"agentpay-{expected_digest}"

    assert derive_stripe_idempotency_key(tenant, key) == expected_key
    assert len(expected_key) == 73


def test_property_34_extreme_unicode_and_null_bytes() -> None:
    """Verifies emojis, CJK characters, RTL Arabic, and embedded null bytes."""
    # Feature: production-readiness-gap-closure, Property 34: Stripe idempotency keys are bounded and anonymous
    cases = [
        ("", ""),
        ("tenant\x00null", "key\x00null"),
        ("🏢_tenant_1", "💳_card_action_99"),
        ("租户_北京", "幂等键_888"),
        ("عميل_تجريبي", "مفتاح_طلب_123"),
        ("tenant\r\nwith\nnewlines", "key\twith\ttabs"),
    ]
    seen = set()
    for t, k in cases:
        derived = derive_stripe_idempotency_key(t, k)
        assert derived.isascii()
        assert len(derived) == 73
        assert derived.startswith("agentpay-")
        seen.add(derived)
    assert len(seen) == len(cases), "All distinct edge cases must yield unique keys"
