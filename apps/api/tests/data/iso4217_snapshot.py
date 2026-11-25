"""Loader for the committed ISO 4217 List One XML snapshot from SIX (Requirement 21.1, C15).

Parses tests/fixtures/iso4217/list-one.xml and metadata.json.
Enforces SHA-256 hash integrity check and parses once per test session.
"""

from __future__ import annotations

import functools
import hashlib
import json

# S314: Use of xml.etree.ElementTree is safe here: the XML file is a committed, trusted
# fixture whose integrity is verified against metadata.json's SHA-256 hash prior to parsing.
import xml.etree.ElementTree as ET  # nosec B314
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True, slots=True)
class IsoCurrencyEntry:
    """Single currency entry from ISO 4217 List One."""

    country_name: str
    currency_name: str
    code: str
    numeric_code: str
    minor_units: int | None  # None for "N.A." (e.g. XTS, precious metals)


@dataclass(frozen=True, slots=True)
class IsoSnapshotMetadata:
    """Metadata for the committed ISO 4217 snapshot."""

    source_url: str
    published_date: str
    amendment_number: int | str
    retrieved_at: str
    sha256: str


@dataclass(frozen=True, slots=True)
class Iso4217Snapshot:
    """Parsed and indexed representation of ISO 4217 List One snapshot."""

    metadata: IsoSnapshotMetadata
    entries: tuple[IsoCurrencyEntry, ...]
    by_code: dict[str, tuple[IsoCurrencyEntry, ...]]
    active_codes: frozenset[str]
    exponents_by_code: dict[str, int | None]
    numeric_codes_by_code: dict[str, str]
    names_by_code: dict[str, str]

    def is_active(self, code: str) -> bool:
        """Return True if currency code is active in List One."""
        return code.strip().upper() in self.active_codes

    def get_exponent(self, code: str) -> int | None:
        """Return minor unit exponent for code, or None if N.A. or unknown."""
        return self.exponents_by_code.get(code.strip().upper())

    def get_numeric_code(self, code: str) -> str | None:
        """Return numeric code for currency code, or None if unknown."""
        return self.numeric_codes_by_code.get(code.strip().upper())

    def get_name(self, code: str) -> str | None:
        """Return currency name for code, or None if unknown."""
        return self.names_by_code.get(code.strip().upper())


def _find_repo_root() -> Path:
    current = Path(__file__).resolve()
    for parent in current.parents:
        if (parent / "pyproject.toml").is_file():
            return parent
    return current.parents[4]


def load_iso4217_snapshot(fixture_dir: Path | None = None) -> Iso4217Snapshot:
    """Load and validate the committed ISO 4217 snapshot against its metadata hash.

    Raises:
        FileNotFoundError: If list-one.xml or metadata.json is missing.
        ValueError: If the computed SHA-256 does not match metadata.json.
    """
    base_dir = fixture_dir or (_find_repo_root() / "tests" / "fixtures" / "iso4217")
    xml_path = base_dir / "list-one.xml"
    meta_path = base_dir / "metadata.json"

    if not xml_path.is_file():
        raise FileNotFoundError(f"ISO 4217 XML snapshot not found at {xml_path}")
    if not meta_path.is_file():
        raise FileNotFoundError(f"ISO 4217 metadata not found at {meta_path}")

    raw_meta: dict[str, Any] = json.loads(meta_path.read_text(encoding="utf-8"))
    expected_hash = str(raw_meta.get("sha256", "")).strip().lower()

    xml_bytes = xml_path.read_bytes()
    computed_hash = hashlib.sha256(xml_bytes).hexdigest().lower()

    if computed_hash != expected_hash:
        raise ValueError(
            f"ISO 4217 snapshot SHA-256 mismatch: expected {expected_hash}, got {computed_hash}"
        )

    meta = IsoSnapshotMetadata(
        source_url=str(raw_meta.get("source_url", "")),
        published_date=str(raw_meta.get("published_date", "")),
        amendment_number=raw_meta.get("amendment_number", ""),
        retrieved_at=str(raw_meta.get("retrieved_at", "")),
        sha256=expected_hash,
    )

    # Safe parsing of hash-verified local fixture
    root = ET.fromstring(xml_bytes)  # noqa: S314  # nosec B314

    entries_list: list[IsoCurrencyEntry] = []
    by_code_map: dict[str, list[IsoCurrencyEntry]] = {}
    exponents_map: dict[str, int | None] = {}
    numeric_codes_map: dict[str, str] = {}
    names_map: dict[str, str] = {}

    for elem in root.findall(".//CcyNtry"):
        code_text = elem.findtext("Ccy")
        if not code_text:
            continue
        code = code_text.strip().upper()

        country_name = (elem.findtext("CtryNm") or "").strip()
        currency_name = (elem.findtext("CcyNm") or "").strip()
        numeric_code = (elem.findtext("CcyNbr") or "").strip()

        mnr_text = elem.findtext("CcyMnrUnts") or elem.findtext("CcyMnrUnt")
        minor_units: int | None = None
        if mnr_text:
            mnr_clean = mnr_text.strip()
            if mnr_clean != "N.A.":
                try:
                    minor_units = int(mnr_clean)
                except ValueError:
                    minor_units = None

        entry = IsoCurrencyEntry(
            country_name=country_name,
            currency_name=currency_name,
            code=code,
            numeric_code=numeric_code,
            minor_units=minor_units,
        )
        entries_list.append(entry)

        if code not in by_code_map:
            by_code_map[code] = [entry]
            exponents_map[code] = minor_units
            numeric_codes_map[code] = numeric_code
            names_map[code] = currency_name
        else:
            by_code_map[code].append(entry)

    frozen_entries = tuple(entries_list)
    frozen_by_code = {k: tuple(v) for k, v in by_code_map.items()}
    active_codes = frozenset(by_code_map.keys())

    return Iso4217Snapshot(
        metadata=meta,
        entries=frozen_entries,
        by_code=frozen_by_code,
        active_codes=active_codes,
        exponents_by_code=exponents_map,
        numeric_codes_by_code=numeric_codes_map,
        names_by_code=names_map,
    )


@functools.lru_cache(maxsize=1)
def get_iso4217_snapshot() -> Iso4217Snapshot:
    """Return the cached ISO 4217 snapshot parsed once per session."""
    return load_iso4217_snapshot()
