"""Sensitive Data Scanner for real-world test data and fixtures (Req 22.3, 28.5, Task 32.3).

Scans text, JSON, and files for prohibited sensitive patterns:
1. Provider key prefixes (rzp_test_, rzp_live_, sk_test_, sk_live_, rk_test_, rk_live_, pk_test_, pk_live_)
2. Stripe webhook secrets (whsec_)
3. Bearer tokens (Bearer ey..., JWT tokens, opaque tokens)
4. Luhn-valid card numbers (13-19 digits satisfying Luhn checksum)
5. CVV fields (3-4 digit security codes in fields named cvv, cvc, card_cvv, etc.)
6. Email addresses (RFC 5322 pattern)
7. Phone numbers (E.164 and common national phone formats)
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any, Final

from agentpay.infrastructure.observability.redaction import is_luhn_valid


class SensitiveType(StrEnum):
    PROVIDER_KEY = "provider_key"
    STRIPE_WEBHOOK_SECRET = "stripe_webhook_secret"
    BEARER_TOKEN = "bearer_token"
    LUHN_CARD_NUMBER = "luhn_card_number"
    CVV_FIELD = "cvv_field"
    EMAIL_ADDRESS = "email_address"
    PHONE_NUMBER = "phone_number"


@dataclass(frozen=True, slots=True)
class SensitiveFinding:
    pattern_type: SensitiveType
    matched_value: str
    path: str
    line_number: int | None = None
    json_pointer: str | None = None
    description: str = ""


# 1. Provider key prefixes
PROVIDER_KEY_REGEX: Final[re.Pattern[str]] = re.compile(
    r"\b(?:rzp_test_|rzp_live_|sk_test_|sk_live_|rk_test_|rk_live_|pk_test_|pk_live_)[a-zA-Z0-9_]*"
)

# 2. Stripe webhook secret
WHSEC_REGEX: Final[re.Pattern[str]] = re.compile(r"\bwhsec_[a-zA-Z0-9_]+")

# 3. Bearer & JWT tokens
BEARER_TOKEN_REGEX: Final[re.Pattern[str]] = re.compile(
    r"(?i)\bbearer\s+[a-zA-Z0-9_\-\.]{8,}|\beyJ[a-zA-Z0-9_-]+\.eyJ[a-zA-Z0-9_-]+\.[a-zA-Z0-9_-]+\b"
)

# 4. Luhn-valid card numbers (13 to 19 digits)
CARD_NUMBER_REGEX: Final[re.Pattern[str]] = re.compile(
    r"\b(?:\d{4}[ -]\d{4}[ -]\d{4}[ -]\d{1,7}|\d{4}[ -]\d{6}[ -]\d{4,5}|\d{13,19})\b"
)

# 5. CVV fields
CVV_KEY_NAMES: Final[frozenset[str]] = frozenset(
    {
        "cvv",
        "cvc",
        "cvn",
        "cid",
        "card_cvv",
        "card_cvc",
        "card_security_code",
        "security_code",
        "verification_value",
        "card_verification_value",
    }
)

CVV_TEXT_REGEX: Final[re.Pattern[str]] = re.compile(
    r"""(?i)\b(?:card_)?(?:cvv|cvc|cvn|cid|security_code)\b[^\w\n]{1,10}["']?(\d{3,4})\b["']?"""
)

# 6. Email addresses
EMAIL_REGEX: Final[re.Pattern[str]] = re.compile(
    r"\b[a-zA-Z0-9_.+-]+@[a-zA-Z0-9]+(?:\.[a-zA-Z0-9-]+)*\.[a-zA-Z]{2,}\b"
)

# 7. Phone numbers (E.164 and common national phone formats)
PHONE_REGEX: Final[re.Pattern[str]] = re.compile(
    r"(?:"
    r"(?<!\w)\+[1-9]\d{6,14}\b"
    r"|"
    r"(?<!\w)\+[1-9]\d{0,2}[-.\s](?:\(?\d{1,4}\)?[-.\s])?\d{2,4}[-.\s]?\d{2,9}\b"
    r"|"
    r"(?<!\w)\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}\b"
    r"|"
    r"(?<!\w)(?:\+91[-.\s]?)?[6-9]\d{9}\b"
    r")"
)


def _scan_scalar_string(text: str) -> list[tuple[SensitiveType, str, str]]:
    """Scans a single scalar string for sensitive patterns."""
    findings: list[tuple[SensitiveType, str, str]] = []

    # 1. Provider keys
    for match in PROVIDER_KEY_REGEX.finditer(text):
        findings.append(
            (
                SensitiveType.PROVIDER_KEY,
                match.group(0),
                f"Detected provider key: {match.group(0)[:12]}...",
            )
        )

    # 2. Stripe webhook secrets
    for match in WHSEC_REGEX.finditer(text):
        findings.append(
            (
                SensitiveType.STRIPE_WEBHOOK_SECRET,
                match.group(0),
                "Detected Stripe webhook secret",
            )
        )

    # 3. Bearer & JWT tokens
    for match in BEARER_TOKEN_REGEX.finditer(text):
        findings.append(
            (
                SensitiveType.BEARER_TOKEN,
                match.group(0),
                "Detected Bearer or JWT token",
            )
        )

    # 4. Luhn-valid card numbers
    for match in CARD_NUMBER_REGEX.finditer(text):
        raw_match = match.group(0)
        digits = re.sub(r"[ -]", "", raw_match)
        if 13 <= len(digits) <= 19 and is_luhn_valid(digits):
            findings.append(
                (
                    SensitiveType.LUHN_CARD_NUMBER,
                    raw_match,
                    f"Detected Luhn-valid card number ({len(digits)} digits)",
                )
            )

    # 5. Email addresses
    for match in EMAIL_REGEX.finditer(text):
        findings.append(
            (
                SensitiveType.EMAIL_ADDRESS,
                match.group(0),
                f"Detected email address: {match.group(0)}",
            )
        )

    # 6. Phone numbers
    for match in PHONE_REGEX.finditer(text):
        findings.append(
            (
                SensitiveType.PHONE_NUMBER,
                match.group(0),
                f"Detected phone number: {match.group(0)}",
            )
        )

    return findings


def scan_text(text: str, filename: str = "<text>") -> list[SensitiveFinding]:
    """Scans raw text line-by-line and also as JSON if parseable."""
    findings: list[SensitiveFinding] = []
    lines = text.splitlines()

    for line_idx, line in enumerate(lines, start=1):
        for ptype, mval, desc in _scan_scalar_string(line):
            findings.append(
                SensitiveFinding(
                    pattern_type=ptype,
                    matched_value=mval,
                    path=filename,
                    line_number=line_idx,
                    description=desc,
                )
            )

        # Check line for CVV text pattern
        for match in CVV_TEXT_REGEX.finditer(line):
            findings.append(
                SensitiveFinding(
                    pattern_type=SensitiveType.CVV_FIELD,
                    matched_value=match.group(1),
                    path=filename,
                    line_number=line_idx,
                    description="Detected CVV/CVC security code",
                )
            )

    # In addition, if JSON container (dict or list), run structured scan and merge unique findings
    try:
        parsed = json.loads(text)
        if isinstance(parsed, (dict, list)):
            json_findings = scan_json(parsed, filename)
            existing_types = {(f.pattern_type, f.matched_value) for f in findings}
            for jf in json_findings:
                if (jf.pattern_type, jf.matched_value) not in existing_types:
                    findings.append(jf)
    except Exception:  # noqa: S110
        pass

    return findings


def scan_json(
    data: Any, filename: str = "<json>", current_pointer: str = ""
) -> list[SensitiveFinding]:
    """Recursively scans a deserialized JSON structure, tracking JSON pointers."""
    findings: list[SensitiveFinding] = []

    if isinstance(data, dict):
        for k, v in data.items():
            str_key = str(k)
            norm_key = str_key.strip().lower().replace("-", "_")
            ptr = f"{current_pointer}/{str_key}"

            # Check CVV field
            if norm_key in CVV_KEY_NAMES:
                val_str = str(v).strip()
                if val_str.isdigit() and len(val_str) in (3, 4):
                    findings.append(
                        SensitiveFinding(
                            pattern_type=SensitiveType.CVV_FIELD,
                            matched_value=val_str,
                            path=filename,
                            json_pointer=ptr,
                            description=f"Detected CVV field under key '{str_key}'",
                        )
                    )

            # Check if key itself contains planted patterns
            for ptype, mval, desc in _scan_scalar_string(str_key):
                findings.append(
                    SensitiveFinding(
                        pattern_type=ptype,
                        matched_value=mval,
                        path=filename,
                        json_pointer=ptr,
                        description=desc,
                    )
                )

            findings.extend(scan_json(v, filename, ptr))

    elif isinstance(data, list):
        for idx, item in enumerate(data):
            findings.extend(scan_json(item, filename, f"{current_pointer}/{idx}"))

    elif isinstance(data, str):
        for ptype, mval, desc in _scan_scalar_string(data):
            findings.append(
                SensitiveFinding(
                    pattern_type=ptype,
                    matched_value=mval,
                    path=filename,
                    json_pointer=current_pointer,
                    description=desc,
                )
            )

    elif isinstance(data, (int, float)):
        digits = str(data)
        if digits.isdigit() and (13 <= len(digits) <= 19) and is_luhn_valid(digits):
            findings.append(
                SensitiveFinding(
                    pattern_type=SensitiveType.LUHN_CARD_NUMBER,
                    matched_value=digits,
                    path=filename,
                    json_pointer=current_pointer,
                    description=f"Detected Luhn-valid numeric card number ({len(digits)} digits)",
                )
            )

    return findings


def scan_file(path: Path | str) -> list[SensitiveFinding]:
    """Reads and scans a single file."""
    p = Path(path)
    if not p.is_file():
        return []
    try:
        content = p.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return []
    return scan_text(content, filename=str(p))


def scan_directory(
    directory: Path | str, extensions: tuple[str, ...] | None = None
) -> list[SensitiveFinding]:
    """Recursively scans a directory for sensitive data across matching file extensions."""
    d = Path(directory)
    if not d.is_dir():
        return []

    valid_exts = extensions or (".json", ".md", ".yaml", ".yml", ".txt")
    findings: list[SensitiveFinding] = []

    for file_path in sorted(d.rglob("*")):
        if file_path.is_file() and any(file_path.name.endswith(ext) for ext in valid_exts):
            findings.extend(scan_file(file_path))

    return findings
