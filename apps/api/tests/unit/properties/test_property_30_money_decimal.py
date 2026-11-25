"""Property 30: Money decimal conversion is exact (Requirements 21.5, 25.4).

# Feature: production-readiness-gap-closure, Property 30: Money decimal conversion is exact
Validates: Requirements 21.5, 25.4
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from agentpay.domain.currencies import CurrencyRegistry
from agentpay.domain.errors import InvalidMoneyError, NegativeMoneyError
from agentpay.domain.money import Money
from properties.strategies import (
    currency_codes,
    decimal_price_strings,
    money,
)


@st.composite
def over_precision_decimal_strings(draw: st.DrawFn, currency: str) -> str:
    """Generate decimal strings with more fractional digits than the currency's exponent."""
    exponent = CurrencyRegistry.get_exponent(currency)
    major = draw(st.integers(min_value=0, max_value=10**9))
    if exponent == 0:
        fraction = draw(st.integers(min_value=1, max_value=99))
        return f"{major}.{fraction}"
    extra_digits = draw(st.integers(min_value=1, max_value=4))
    total_digits = exponent + extra_digits
    fraction = draw(st.integers(min_value=0, max_value=10**total_digits - 1))
    return f"{major}.{fraction:0{total_digits}d}"


@given(m=money())
@settings(max_examples=100)
def test_money_decimal_roundtrip_string(m: Money) -> None:
    # Feature: production-readiness-gap-closure, Property 30: Money decimal conversion is exact
    s = m.to_decimal_str()
    recovered = Money.from_decimal(s, m.currency)
    assert recovered == m
    assert recovered.minor_units == m.minor_units
    assert recovered.currency == m.currency


@given(m=money())
@settings(max_examples=100)
def test_money_decimal_roundtrip_decimal_object(m: Money) -> None:
    # Feature: production-readiness-gap-closure, Property 30: Money decimal conversion is exact
    d = m.to_decimal()
    assert isinstance(d, Decimal)
    recovered = Money.from_decimal(d, m.currency)
    assert recovered == m
    assert recovered.minor_units == m.minor_units
    assert recovered.currency == m.currency


@given(currency=currency_codes(), data=st.data())
@settings(max_examples=100)
def test_decimal_price_string_matches_exact_decimal_arithmetic(
    currency: str, data: st.DataObject
) -> None:
    # Feature: production-readiness-gap-closure, Property 30: Money decimal conversion is exact
    price_str = data.draw(decimal_price_strings(currency))
    exp = CurrencyRegistry.get_exponent(currency)

    # String conversion
    m_from_str = Money.from_decimal(price_str, currency)
    expected_minor = int(Decimal(price_str) * (Decimal(10) ** exp))
    assert m_from_str.minor_units == expected_minor
    assert m_from_str.currency == currency

    # Decimal object conversion
    d = Decimal(price_str)
    m_from_d = Money.from_decimal(d, currency)
    assert m_from_d == m_from_str
    assert m_from_d.minor_units == expected_minor


@given(currency=currency_codes(), data=st.data())
@settings(max_examples=100)
def test_from_decimal_rejects_over_precision(currency: str, data: st.DataObject) -> None:
    # Feature: production-readiness-gap-closure, Property 30: Money decimal conversion is exact
    bad_str = data.draw(over_precision_decimal_strings(currency))
    bad_dec = Decimal(bad_str)

    with pytest.raises(InvalidMoneyError):
        Money.from_decimal(bad_str, currency)

    with pytest.raises(InvalidMoneyError):
        Money.from_decimal(bad_dec, currency)


@given(currency=currency_codes())
@settings(max_examples=50)
def test_from_decimal_rejects_non_finite_negatives_and_bad_types(currency: str) -> None:
    # Feature: production-readiness-gap-closure, Property 30: Money decimal conversion is exact
    # Non-finite Decimals
    for non_finite in [Decimal("NaN"), Decimal("Infinity"), Decimal("-Infinity")]:
        with pytest.raises(InvalidMoneyError):
            Money.from_decimal(non_finite, currency)

    # Negative Decimals and strings
    with pytest.raises(NegativeMoneyError):
        Money.from_decimal(Decimal("-10.00"), currency)
    with pytest.raises(NegativeMoneyError):
        Money.from_decimal("-10.00", currency)

    # Non-decimal, non-string types
    for bad in [10.5, 1050, True, False, None, [10], {"val": 10}]:
        with pytest.raises(InvalidMoneyError):
            Money.from_decimal(bad, currency)  # type: ignore[arg-type]


@given(m=money())
@settings(max_examples=100)
def test_money_from_minor_units_and_format_minor_units(m: Money) -> None:
    # Feature: production-readiness-gap-closure, Property 30: Money decimal conversion is exact
    constructed = Money.from_minor_units(m.minor_units, m.currency)
    assert constructed == m
    assert constructed.format_minor_units() == m.to_decimal_str()
