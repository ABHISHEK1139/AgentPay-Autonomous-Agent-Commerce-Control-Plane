"""F-48: blueprint gate counts must agree with the machine-recorded gate outputs."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[5]


def test_f48_blueprint_counts_match_recorded_gate_runs() -> None:
    blueprint = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    section = blueprint.split("## 0.1 ", 1)[1].split("## 0.2 ", 1)[0]
    register = (ROOT / "docs/engineering/gap-register.md").read_text(encoding="utf-8")
    runs = register.split("## Gate runs", 1)[1].split("\n## ", 1)[0]
    recorded: dict[str, int] = {}
    patterns = {
        "format": r"`uv run ruff format --check \.` \| .*?`(\d+) files already formatted",
        "mypy": r"`uv run mypy` \| .*?no issues found in (\d+) source files",
        "pytest": r"`uv run pytest` \| .*?`(\d+) passed",
        "skipped": r"`uv run pytest` \| .*?`\d+ passed, (\d+) skipped",
        "web": r"`node --test tests/web\.test\.mjs` \| .*?`(\d+) passed",
    }
    for name, pattern in patterns.items():
        matches = re.findall(pattern, runs)
        assert matches, f"No recorded gate output for {name}"
        recorded[name] = int(matches[-1])

    actual_patterns = {
        "format": r"`ruff format --check` \((\d+) files\)",
        "mypy": r"`mypy --strict`\s*\((\d+) files, clean\)",
        "pytest": r"`pytest` \(\*\*(\d+) passed, 0 failed,",
        "skipped": r"`pytest` \(\*\*\d+ passed, 0 failed, (\d+) skipped",
        "web": r"\*\*Auxiliary suites, all green:\*\* (\d+) node web tests",
    }
    actual: dict[str, int] = {}
    for name, pattern in actual_patterns.items():
        match = re.search(pattern, section)
        assert match, f"Missing blueprint gate count for {name}"
        actual[name] = int(match.group(1))
    assert actual == recorded, "AGENTS.md section 0.1 contains stale verified gate counts"
