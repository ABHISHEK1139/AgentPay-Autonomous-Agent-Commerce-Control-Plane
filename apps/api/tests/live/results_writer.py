"""Live test results writer with redaction and compliance disclaimers (Task 37.1, Req 23.6, 27.5, 28.1)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from agentpay.infrastructure.observability.redaction import redact

REPO_ROOT = Path(__file__).resolve().parents[4]
DEFAULT_RESULTS_DIR = REPO_ROOT / "docs" / "engineering" / "live-results"

OBSERVATION_STATEMENT = (
    "Observed live provider behavior without certification claims. "
    "Functional observations only; no claim of production quality or formal certification."
)


def write_live_results(
    suite: str,
    results: dict[str, Any],
    results_dir: Path | None = None,
) -> Path:
    """Safely format, redact, and write live provider test results to disk.

    Applies recursive key and credit card redaction via agentpay.infrastructure.observability.redaction.redact
    so that zero secrets, API keys, webhook secrets, tokens, or card numbers are written to files (Req 28.1).
    Attaches the required functional observation disclaimer (Req 23.6, 27.5).
    """
    out_dir = results_dir if results_dir is not None else DEFAULT_RESULTS_DIR
    out_dir.mkdir(parents=True, exist_ok=True)

    date_str = datetime.now(UTC).date().isoformat()
    target_path = out_dir / f"{suite}-{date_str}.json"

    payload: dict[str, Any] = {
        "suite": suite,
        "date": date_str,
        "statement": OBSERVATION_STATEMENT,
        "results": results,
    }

    sanitized = redact(payload)
    content = json.dumps(sanitized, indent=2, sort_keys=True)
    target_path.write_text(content, encoding="utf-8")
    return target_path
