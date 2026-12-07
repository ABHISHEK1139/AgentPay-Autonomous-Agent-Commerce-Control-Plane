"""Unit tests for the ISO 4217 snapshot loader (Task 31.1, Requirement 21.1).

Validates:
1. Loading and parsing of committed tests/fixtures/iso4217/list-one.xml and metadata.json.
2. Metadata properties (source_url, published_date, amendment_number, sha256).
3. Cache behaviour of get_iso4217_snapshot().
4. Error conditions: missing files, SHA-256 hash mismatches.
5. Accurate parsing of exponents, numeric codes, names, and active status.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from data.iso4217_snapshot import get_iso4217_snapshot, load_iso4217_snapshot


def test_load_iso4217_snapshot_success() -> None:
    snapshot = get_iso4217_snapshot()

    assert snapshot.metadata.published_date == "2026-09-17"
    assert snapshot.metadata.amendment_number == 180
    assert "six-group.com" in snapshot.metadata.source_url
    assert len(snapshot.metadata.sha256) == 64

    # SIX List One contains 280 country nodes: 3 have no universal currency,
    # leaving 277 valid currency entries across 178 unique active codes.
    assert len(snapshot.entries) == 277
    assert len(snapshot.active_codes) == 178

    # Spot checks of major currencies
    assert snapshot.is_active("USD") is True
    assert snapshot.get_exponent("USD") == 2
    assert snapshot.get_numeric_code("USD") == "840"

    assert snapshot.is_active("EUR") is True
    assert snapshot.get_exponent("EUR") == 2
    assert snapshot.get_numeric_code("EUR") == "978"

    assert snapshot.is_active("JPY") is True
    assert snapshot.get_exponent("JPY") == 0
    assert snapshot.get_numeric_code("JPY") == "392"

    assert snapshot.is_active("KWD") is True
    assert snapshot.get_exponent("KWD") == 3
    assert snapshot.get_numeric_code("KWD") == "414"

    assert snapshot.is_active("CLF") is True
    assert snapshot.get_exponent("CLF") == 4
    assert snapshot.get_numeric_code("CLF") == "990"

    # Testing currency code XTS has N.A. minor units in List One
    assert snapshot.is_active("XTS") is True
    assert snapshot.get_exponent("XTS") is None
    assert snapshot.get_numeric_code("XTS") == "963"

    # Historic currency BGN is absent from active List One
    assert snapshot.is_active("BGN") is False
    assert snapshot.get_exponent("BGN") is None
    assert snapshot.get_numeric_code("BGN") is None
    assert snapshot.get_name("BGN") is None


def test_get_iso4217_snapshot_is_cached() -> None:
    first = get_iso4217_snapshot()
    second = get_iso4217_snapshot()
    assert first is second


def test_load_iso4217_snapshot_from_lf_checkout(tmp_path: Path) -> None:
    """The committed LF bytes must match the digest on every checkout platform."""
    fixture_dir = Path(__file__).resolve().parents[4] / "tests" / "fixtures" / "iso4217"
    raw_xml = (fixture_dir / "list-one.xml").read_bytes()
    (tmp_path / "list-one.xml").write_bytes(raw_xml.replace(b"\r\n", b"\n"))
    (tmp_path / "metadata.json").write_bytes((fixture_dir / "metadata.json").read_bytes())

    snapshot = load_iso4217_snapshot(tmp_path)
    assert snapshot.get_exponent("JPY") == 0
    assert snapshot.get_exponent("KWD") == 3


def test_load_iso4217_snapshot_missing_files(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match="ISO 4217 XML snapshot not found"):
        load_iso4217_snapshot(tmp_path)

    xml_dummy = tmp_path / "list-one.xml"
    xml_dummy.write_text("<root/>", encoding="utf-8")
    with pytest.raises(FileNotFoundError, match="ISO 4217 metadata not found"):
        load_iso4217_snapshot(tmp_path)


def test_load_iso4217_snapshot_hash_mismatch(tmp_path: Path) -> None:
    xml_dummy = tmp_path / "list-one.xml"
    xml_dummy.write_text("<ISO_4217/>", encoding="utf-8")

    meta_dummy = tmp_path / "metadata.json"
    meta_dummy.write_text(
        json.dumps(
            {
                "source_url": "https://example.com/test.xml",
                "published_date": "2026-09-17",
                "amendment_number": 180,
                "retrieved_at": "2026-11-24T05:00:00Z",
                "sha256": "0000000000000000000000000000000000000000000000000000000000000000",
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="ISO 4217 snapshot SHA-256 mismatch"):
        load_iso4217_snapshot(tmp_path)
