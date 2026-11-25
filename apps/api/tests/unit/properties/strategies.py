"""Shared Hypothesis strategies for the production-readiness property tests.

Property tests import from here (``from properties.strategies import ...``) instead of
defining private generators, so each input space is described once. Generators for signed
webhooks, token claims, DPoP proofs, protocol payloads, proxy chains, and planted secrets are
added here by the tasks that introduce the behaviour they exercise.
"""

from __future__ import annotations

from hypothesis import strategies as st

from agentpay.domain.currencies import CurrencyRegistry
from agentpay.domain.money import Money

_ID_ALPHABET = "abcdefghijklmnopqrstuvwxyz0123456789"
# RFC 9110 "token" characters, lowercased (header names are case-insensitive).
_HEADER_NAME_ALPHABET = "abcdefghijklmnopqrstuvwxyz0123456789!#$%&'*+-.^_`|~"
# Visible ASCII (0x21-0x7E) plus space; no control characters, so no header injection.
_HEADER_VALUE_ALPHABET = "".join(chr(code) for code in range(0x20, 0x7F))

# Upper bound for generated minor units; large enough to cross every approval tier without
# producing values no provider accepts.
MAX_MINOR_UNITS = 10**12


def currency_codes() -> st.SearchStrategy[str]:
    """Every currency code in the ISO 4217 registry."""
    return st.sampled_from(CurrencyRegistry.supported_currencies())


def minor_unit_amounts(
    *, min_value: int = 0, max_value: int = MAX_MINOR_UNITS
) -> st.SearchStrategy[int]:
    """Integer minor-unit amounts (never floats), non-negative by default."""
    return st.integers(min_value=min_value, max_value=max_value)


def money(
    currency: str | None = None,
    *,
    min_minor_units: int = 0,
    max_minor_units: int = MAX_MINOR_UNITS,
) -> st.SearchStrategy[Money]:
    """Non-negative ``Money`` in a registry currency (or the one given)."""
    codes = st.just(currency) if currency is not None else currency_codes()
    return st.builds(
        Money,
        minor_units=st.integers(min_value=min_minor_units, max_value=max_minor_units),
        currency=codes,
    )


@st.composite
def decimal_price_strings(draw: st.DrawFn, currency: str) -> str:
    """Decimal strings that are valid for ``currency``: no more fractional digits than its
    exponent, and none for exponent-0 currencies."""
    exponent = CurrencyRegistry.get_exponent(currency)
    major = draw(st.integers(min_value=0, max_value=10**9))
    if exponent == 0:
        return str(major)
    fraction_digits = draw(st.integers(min_value=0, max_value=exponent))
    if fraction_digits == 0:
        return str(major)
    fraction = draw(st.integers(min_value=0, max_value=10**fraction_digits - 1))
    return f"{major}.{fraction:0{fraction_digits}d}"


def prefixed_ids(prefix: str) -> st.SearchStrategy[str]:
    """Opaque identifiers such as ``tenant_3k9`` with a fixed prefix."""
    return st.text(alphabet=_ID_ALPHABET, min_size=1, max_size=12).map(lambda s: f"{prefix}_{s}")


def tenant_ids() -> st.SearchStrategy[str]:
    return prefixed_ids("tenant")


def distinct_tenant_pairs() -> st.SearchStrategy[tuple[str, str]]:
    """Two different tenant IDs, for cross-tenant isolation properties."""
    return st.tuples(tenant_ids(), tenant_ids()).filter(lambda pair: pair[0] != pair[1])


# Live-mode credential prefixes exactly as Req 28.3 lists them. Kept independent of
# ``support.live_guard.LIVE_CREDENTIAL_PREFIXES`` so property tests check the guard against
# the requirement rather than against itself.
LIVE_CREDENTIAL_PREFIXES_REQ_28_3: tuple[str, ...] = (
    "rzp_live_",
    "sk_live_",
    "rk_live_",
    "pk_live_",
)
TEST_MODE_CREDENTIAL_PREFIXES: tuple[str, ...] = ("rzp_test_", "sk_test_", "rk_test_", "pk_test_")

# Every generated live credential carries this token right after its prefix. It mixes
# lowercase letters and digits, so it can never occur in an uppercase variable name or in the
# guard's fixed message text (which has no digits): finding it in a message proves a leak.
LIVE_SECRET_MARKER = "s3cr3t"


def environment_variable_names() -> st.SearchStrategy[str]:
    """POSIX-style uppercase environment variable names such as ``STRIPE_SECRET_KEY``."""
    return st.from_regex(r"[A-Z][A-Z0-9_]{0,23}", fullmatch=True)


def live_credential_values() -> st.SearchStrategy[str]:
    """Values that start with a Req 28.3 live prefix, followed by ``LIVE_SECRET_MARKER`` and
    arbitrary text."""
    return st.builds(
        lambda prefix, tail: f"{prefix}{LIVE_SECRET_MARKER}{tail}",
        st.sampled_from(LIVE_CREDENTIAL_PREFIXES_REQ_28_3),
        st.text(max_size=24),
    )


@st.composite
def _case_variant_live_prefixes(draw: st.DrawFn) -> str:
    """A live prefix with at least one letter upper-cased, e.g. ``SK_LIVE_`` or ``rzp_Live_``."""
    prefix = draw(st.sampled_from(LIVE_CREDENTIAL_PREFIXES_REQ_28_3))
    letter_positions = [index for index, char in enumerate(prefix) if char.isalpha()]
    forced = draw(st.sampled_from(letter_positions))
    flips = draw(st.lists(st.booleans(), min_size=len(prefix), max_size=len(prefix)))
    return "".join(
        char.upper() if index == forced or flips[index] else char
        for index, char in enumerate(prefix)
    )


def non_live_credential_values() -> st.SearchStrategy[str]:
    """Values that must never trip the live-credential guard.

    Covers test-mode prefixes (``sk_test_``...), case variants of live prefixes
    (``SK_LIVE_``...), live prefixes appearing after the first character, and arbitrary text.
    """
    tail = st.text(max_size=24)
    test_mode = st.builds(
        lambda prefix, rest: prefix + rest, st.sampled_from(TEST_MODE_CREDENTIAL_PREFIXES), tail
    )
    case_variant = st.builds(
        lambda prefix, rest: prefix + rest, _case_variant_live_prefixes(), tail
    )
    mid_string = st.builds(
        lambda lead, prefix, rest: lead + prefix + rest,
        st.text(min_size=1, max_size=12),
        st.sampled_from(LIVE_CREDENTIAL_PREFIXES_REQ_28_3),
        tail,
    )
    return st.one_of(test_mode, case_variant, mid_string, st.text(max_size=48)).filter(
        lambda value: not value.startswith(LIVE_CREDENTIAL_PREFIXES_REQ_28_3)
    )


def header_names() -> st.SearchStrategy[str]:
    """Lowercase RFC 9110 token header names, the form ``RequestContext.headers`` uses."""
    return st.text(alphabet=_HEADER_NAME_ALPHABET, min_size=1, max_size=24)


def header_values() -> st.SearchStrategy[str]:
    """Header values of visible ASCII and spaces, without leading or trailing whitespace."""
    return st.text(alphabet=_HEADER_VALUE_ALPHABET, max_size=64).map(str.strip)


def header_dicts(
    *, required: dict[str, str] | None = None, max_extra: int = 8
) -> st.SearchStrategy[dict[str, str]]:
    """Arbitrary request headers, always containing ``required`` (keys lowercased) unchanged.

    Extra headers never overwrite a required one, so a property can pin e.g. a signature
    header while every other header varies.
    """
    pinned = {name.lower(): value for name, value in (required or {}).items()}
    extras = st.dictionaries(
        header_names().filter(lambda name: name not in pinned),
        header_values(),
        max_size=max_extra,
    )
    return extras.map(lambda extra: {**extra, **pinned})
