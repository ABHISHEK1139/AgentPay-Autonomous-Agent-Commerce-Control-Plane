"""Tests verifying that committed provider fixtures contain no sensitive data (Req 22.3, 28.5)."""

from __future__ import annotations

from pathlib import Path

import pytest

from data.sensitive_data_scanner import (
    SensitiveType,
    scan_directory,
    scan_json,
    scan_text,
)

REPO_ROOT = Path(__file__).resolve().parents[4]
PROVIDERS_DIR = REPO_ROOT / "tests" / "fixtures" / "providers"
CATALOG_DIR = REPO_ROOT / "tests" / "fixtures" / "catalog"
INJECTION_DIR = REPO_ROOT / "tests" / "fixtures" / "injection"


def test_provider_fixtures_contain_no_sensitive_data() -> None:
    """Verifies that all provider fixtures contain no keys, tokens, PANs, CVVs, emails, or phones."""
    if not PROVIDERS_DIR.exists():
        pytest.skip(f"Provider fixtures directory not found at {PROVIDERS_DIR}")

    fixtures = list(PROVIDERS_DIR.rglob("*.json"))
    if not fixtures:
        pytest.skip(f"No fixture JSON files found in {PROVIDERS_DIR}")

    findings = scan_directory(PROVIDERS_DIR)
    assert not findings, (
        f"Found {len(findings)} sensitive items in provider fixtures:\n"
        + "\n".join(
            f"- {f.pattern_type.value} at {f.path}:{f.line_number or f.json_pointer}: {f.matched_value}"
            for f in findings
        )
    )


def test_catalog_fixtures_contain_no_sensitive_data() -> None:
    """Verifies that catalog fixtures contain no sensitive data (Req 25.1, 28.5)."""
    if not CATALOG_DIR.exists():
        pytest.skip(f"Catalog fixtures directory not found at {CATALOG_DIR}")

    fixtures = list(CATALOG_DIR.rglob("*.json"))
    if not fixtures:
        pytest.skip(f"No fixture JSON files found in {CATALOG_DIR}")

    findings = scan_directory(CATALOG_DIR)
    assert not findings, (
        f"Found {len(findings)} sensitive items in catalog fixtures:\n"
        + "\n".join(
            f"- {f.pattern_type.value} at {f.path}:{f.line_number or f.json_pointer}: {f.matched_value}"
            for f in findings
        )
    )


def test_injection_fixtures_contain_no_sensitive_data() -> None:
    """Verifies that prompt-injection corpus contains no sensitive data (Req 26.1, 28.5)."""
    if not INJECTION_DIR.exists():
        pytest.skip(f"Injection fixtures directory not found at {INJECTION_DIR}")

    fixtures = list(INJECTION_DIR.rglob("*.json"))
    if not fixtures:
        pytest.skip(f"No fixture JSON files found in {INJECTION_DIR}")

    findings = scan_directory(INJECTION_DIR)
    assert not findings, (
        f"Found {len(findings)} sensitive items in injection fixtures:\n"
        + "\n".join(
            f"- {f.pattern_type.value} at {f.path}:{f.line_number or f.json_pointer}: {f.matched_value}"
            for f in findings
        )
    )


def test_scanner_detects_all_required_pattern_types() -> None:
    """Unit tests for the scanner on each of the 7 sensitive categories."""
    # 1. Provider keys
    for key in (
        "rzp_test_12345",
        "rzp_live_secret",
        "sk_test_51Abc",
        "sk_live_prod",
        "rk_test_x",
        "pk_live_y",
    ):
        findings = scan_text(f'{{"key": "{key}"}}')
        assert any(f.pattern_type == SensitiveType.PROVIDER_KEY for f in findings)

    # 2. whsec_
    findings = scan_text('{"secret": "whsec_abcdef1234567890"}')
    assert any(f.pattern_type == SensitiveType.STRIPE_WEBHOOK_SECRET for f in findings)

    # 3. Bearer & JWT
    findings = scan_text('{"auth": "Bearer secret_bearer_token_xyz"}')
    assert any(f.pattern_type == SensitiveType.BEARER_TOKEN for f in findings)
    jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.xyz_signature"
    findings = scan_text(f'{{"token": "{jwt}"}}')
    assert any(f.pattern_type == SensitiveType.BEARER_TOKEN for f in findings)

    # 4. Luhn card number
    findings = scan_text('{"card": "4111 1111 1111 1111"}')
    assert any(f.pattern_type == SensitiveType.LUHN_CARD_NUMBER for f in findings)

    # 5. CVV field
    findings = scan_json({"cvv": "123"})
    assert any(f.pattern_type == SensitiveType.CVV_FIELD for f in findings)

    # 6. Email address
    findings = scan_text('{"customer": "user@example.com"}')
    assert any(f.pattern_type == SensitiveType.EMAIL_ADDRESS for f in findings)

    # 7. Phone number
    findings = scan_text('{"phone": "+14155552671"}')
    assert any(f.pattern_type == SensitiveType.PHONE_NUMBER for f in findings)
