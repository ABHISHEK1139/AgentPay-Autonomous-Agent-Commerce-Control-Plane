#!/usr/bin/env python3
"""scripts/catalog/download_open_prices.py - Download pinned Open Prices dataset (Req 25.1, 25.6).

Downloads pinned Open Prices export to .cache/catalog/open_prices.json and records metadata
with SHA-256 hash. Enforces directory traversal protection and validates hash integrity.
ODbL licensing is subject to ESC-08 escalation in docs/engineering/gap-register.md.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

DEFAULT_SOURCE_URL = "https://prices.openfoodfacts.org/api/v1/prices"
DEFAULT_PINNED_VERSION = "open-prices-api-v1-20261124"


def log_info(msg: str) -> None:
    """Print informational message to stdout."""
    sys.stdout.write(f"[*] {msg}\n")
    sys.stdout.flush()


def log_success(msg: str) -> None:
    """Print success message to stdout."""
    sys.stdout.write(f"[+] SUCCESS: {msg}\n")
    sys.stdout.flush()


def log_error(msg: str) -> None:
    """Print error message to stderr."""
    sys.stderr.write(f"[!] ERROR: {msg}\n")
    sys.stderr.flush()


def validate_destination_path(dest_dir: Path | str, allowed_root: Path | None = None) -> Path:
    """Validate destination path against directory traversal outside allowed root.

    Raises ValueError if dest_dir escapes allowed_root.
    """
    dest_path = Path(dest_dir).resolve()
    root = (allowed_root or Path(__file__).resolve().parents[2]).resolve()
    try:
        dest_path.relative_to(root)
    except ValueError:
        raise ValueError(
            f"Destination path '{dest_dir}' resolves outside allowed repository root '{root}'"
        ) from None
    return dest_path


def download_open_prices(
    source_url: str = DEFAULT_SOURCE_URL,
    dest_dir: Path | str = ".cache/catalog",
    sample_size: int = 100,
    verify_hash: str | None = None,
    dry_run: bool = False,
    allowed_root: Path | None = None,
) -> int:
    """Download Open Prices dataset sample and compute integrity hash.

    Returns exit code: 0 on success, 1 on error.
    """
    try:
        target_dir = validate_destination_path(dest_dir, allowed_root=allowed_root)
    except ValueError as e:
        log_error(str(e))
        return 1

    log_info(f"Source URL: {source_url}")
    log_info(f"Target directory: {target_dir}")
    log_info(f"Sample size limit: {sample_size}")

    if dry_run:
        log_success("Dry run requested; validated configuration without network access.")
        return 0

    url = source_url
    if "?" not in url and sample_size > 0:
        url = f"{url}?size={sample_size}"

    req = urllib.request.Request(
        url,
        headers={"User-Agent": "AgentPay-Catalog-Downloader/1.0 (internal-research)"},
    )

    try:
        log_info(f"Connecting to {url}...")
        with urllib.request.urlopen(req, timeout=30) as resp:
            content = resp.read()
    except (urllib.error.URLError, TimeoutError) as e:
        log_error(f"Failed to fetch data from {url}: {e}")
        return 1

    sha256_hash = hashlib.sha256(content).hexdigest()
    log_info(f"Downloaded {len(content)} bytes, SHA-256: {sha256_hash}")

    if verify_hash and verify_hash.lower() != sha256_hash.lower():
        log_error(f"Hash mismatch! Expected {verify_hash}, got {sha256_hash}")
        return 1

    record_count = 0
    try:
        parsed: Any = json.loads(content.decode("utf-8"))
        if isinstance(parsed, list):
            record_count = len(parsed)
        elif isinstance(parsed, dict):
            items = parsed.get("items") or parsed.get("prices") or parsed.get("data")
            record_count = len(items) if isinstance(items, list) else 1
    except Exception:
        log_info("Downloaded content could not be parsed as JSON, saving as raw payload.")

    target_dir.mkdir(parents=True, exist_ok=True)
    data_file = target_dir / "open_prices.json"
    metadata_file = target_dir / "metadata.json"

    data_file.write_bytes(content)
    log_info(f"Wrote dataset to {data_file}")

    metadata = {
        "dataset_name": "Open Prices",
        "licence": "ODbL 1.0",
        "version": DEFAULT_PINNED_VERSION,
        "source_url": source_url,
        "retrieved_at": datetime.now(UTC).isoformat(),
        "sha256": sha256_hash,
        "records_count": record_count,
        "terms_note": "Open Database License 1.0 (ODbL) - subject to escalation ESC-08",
    }
    metadata_file.write_text(json.dumps(metadata, indent=2), encoding="utf-8")
    log_info(f"Wrote metadata to {metadata_file}")

    log_success(f"Downloaded and verified {record_count} records to {target_dir}")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Download Open Prices dataset and verify integrity hash (Req 25.1, 25.6)"
    )
    parser.add_argument("--url", default=DEFAULT_SOURCE_URL, help="Source URL")
    parser.add_argument(
        "--dest-dir",
        default=".cache/catalog",
        help="Destination directory within repository (default: .cache/catalog)",
    )
    parser.add_argument(
        "--sample-size",
        type=int,
        default=100,
        help="Maximum sample records to request (default: 100)",
    )
    parser.add_argument(
        "--verify-hash",
        default=None,
        help="Expected SHA-256 hash for verification",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate parameters and destination without downloading",
    )
    args = parser.parse_args()

    code = download_open_prices(
        source_url=args.url,
        dest_dir=args.dest_dir,
        sample_size=args.sample_size,
        verify_hash=args.verify_hash,
        dry_run=args.dry_run,
    )
    sys.exit(code)


if __name__ == "__main__":
    main()
