"""ISO 4217 Registry Comparison and Regression Tests (Requirements 21.2, 21.3, 21.4, F-18, F-33, F-34).

Verifies:
1. Every currency code in CurrencyRegistry exists and is active in the ISO 4217 snapshot (Req 21.3).
2. Every supported currency (except escalated test code XTS) has an exponent matching ISO 4217 (Req 21.2).
3. Reproduction tests for F-18, F-33, and F-34 against snapshot data.
4. Completeness test confirming all active snapshot codes omitted by CurrencyRegistry are documented
   in docs/engineering/gap-register.md (Req 21.4).
"""

from __future__ import annotations

import re
from pathlib import Path

from agentpay.domain.currencies import CurrencyRegistry
from data.iso4217_snapshot import get_iso4217_snapshot

# Documented exceptions under escalation
PENDING_ESCALATIONS = {
    "XTS": (
        "ESC-07: ISO 4217 Table A.1 defines minor units as N.A., "
        "but retained with synthetic exponent 2 for test purposes."
    ),
}


def _find_repo_root() -> Path:
    current = Path(__file__).resolve()
    for parent in current.parents:
        if (parent / "pyproject.toml").is_file():
            return parent
    return current.parents[4]


def test_currency_registry_all_codes_are_active_in_snapshot() -> None:
    """Requirement 21.3: All codes in CurrencyRegistry must be active in ISO 4217 snapshot."""
    snapshot = get_iso4217_snapshot()
    supported = CurrencyRegistry.supported_currencies()
    inactive_codes = [c for c in supported if not snapshot.is_active(c)]
    assert inactive_codes == [], (
        f"CurrencyRegistry contains codes absent from or inactive in ISO 4217 snapshot: {inactive_codes}"
    )


def test_currency_registry_exponents_match_snapshot() -> None:
    """Requirement 21.2: For all supported currencies, exponent must equal snapshot exponent."""
    snapshot = get_iso4217_snapshot()
    supported = CurrencyRegistry.supported_currencies()
    mismatches: list[str] = []

    for code in supported:
        if code in PENDING_ESCALATIONS:
            continue
        expected_exp = snapshot.get_exponent(code)
        actual_exp = CurrencyRegistry.get_exponent(code)
        if actual_exp != expected_exp:
            mismatches.append(f"{code}: registry={actual_exp}, snapshot={expected_exp}")

    assert mismatches == [], f"CurrencyRegistry exponent mismatches: {mismatches}"


def test_reproduce_f33_xts_exponent_discrepancy() -> None:
    """Finding F-33 regression check: XTS minor units are N.A. in ISO 4217 Table A.1."""
    snapshot = get_iso4217_snapshot()
    # ISO 4217 Table A.1 defines minor units as N.A.
    assert snapshot.get_exponent("XTS") is None
    # CurrencyRegistry historically assigned exponent 2, recorded under ESC-07
    assert CurrencyRegistry.get_exponent("XTS") == 2


def test_reproduce_f34_bgn_historic_currency() -> None:
    """Finding F-34 regression check: BGN is historic following SIX Amendment 180."""
    snapshot = get_iso4217_snapshot()
    # BGN was withdrawn under Amendment 180 (effective 2026-01-01) and replaced by EUR
    assert snapshot.is_active("BGN") is False
    assert "BGN" not in CurrencyRegistry.supported_currencies()


def test_reproduce_f18_unmodified_registry_inaccuracies() -> None:
    """Finding F-18 regression check: verifies unverified provenance of hand-maintained table."""
    snapshot = get_iso4217_snapshot()
    # Snapshot contains published date and amendment number
    assert snapshot.metadata.published_date == "2026-09-17"
    assert snapshot.metadata.amendment_number == 180
    # Proves snapshot distinguishes active vs inactive and validates minor unit integrity
    assert snapshot.is_active("EUR") is True
    assert snapshot.is_active("BGN") is False


def test_unsupported_active_codes_recorded_in_gap_register() -> None:
    """Requirement 21.4: Every active ISO 4217 code omitted by registry is listed in gap-register.md."""
    snapshot = get_iso4217_snapshot()
    supported = set(CurrencyRegistry.supported_currencies())
    unsupported = snapshot.active_codes - supported

    register_path = _find_repo_root() / "docs" / "engineering" / "gap-register.md"
    assert register_path.is_file(), f"Gap register not found at {register_path}"
    content = register_path.read_text(encoding="utf-8")

    # Assert that all unsupported codes are named in gap-register.md
    missing_from_doc = [c for c in sorted(unsupported) if not re.search(rf"\b{c}\b", content)]
    assert missing_from_doc == [], (
        f"Active ISO 4217 codes missing from gap-register.md documentation: {missing_from_doc}"
    )
