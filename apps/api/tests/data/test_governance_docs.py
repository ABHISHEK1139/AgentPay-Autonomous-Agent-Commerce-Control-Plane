"""Smoke test for the governance documents of the production-readiness gap-closure spec.

The Gap_Register (`docs/engineering/gap-register.md`) is the evidence record for every finding
(Requirement 2). This test parses its findings table and escalation table and checks that:

- findings F-01 to F-18 are all listed, and every finding ID is unique (Requirement 2.1);
- every finding row has an ID, a tier, and one of the allowed status values;
- `NOT_REPRODUCED` rows name a regression test and a reason (Requirement 2.3);
- `FIXED` rows name a regression test, the Verification_Gates output counts, and a date
  (Requirement 2.4);
- `ESCALATED` rows have a matching entry in the escalation table that states the decision
  required (Requirement 2.5).

The checker is a pure function over the document text, so the self-tests below can prove it
rejects malformed registers. Without them, a parser that found no rows would pass vacuously.
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from pathlib import Path

ALLOWED_STATUSES = frozenset({"OPEN", "REPRODUCED", "FIXED", "NOT_REPRODUCED", "ESCALATED"})
ALLOWED_TIERS = frozenset({"1", "2", "3"})
REQUIRED_FINDING_IDS = tuple(f"F-{number:02d}" for number in range(1, 19))
EMPTY_CELL = "—"

FINDINGS_HEADING = "## Findings"
ESCALATIONS_HEADING = "## Escalated items"
FINDINGS_COLUMNS = (
    "ID",
    "Tier",
    "Title",
    "Location",
    "Status",
    "Evidence",
    "Regression test",
    "Gate counts",
    "Date",
)
ESCALATION_COLUMNS = (
    "ID",
    "Item",
    "Decision required",
    "Options and trade-offs",
    "Blocked requirements",
    "Status",
    "Date",
)

# Keep zero-padded original IDs while permitting the register to grow past F-99.
FINDING_ID_PATTERN = re.compile(r"^F-\d{2,}$")
STATUS_PATTERN = re.compile(r"^`([A-Z_]+)`$")
ISO_DATE_PATTERN = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
# A pipe preceded by a backslash is part of the cell text, not a column separator.
CELL_SEPARATOR = re.compile(r"(?<!\\)\|")
# Regression-test cells that only describe a test still to be written.
UNWRITTEN_TEST_PREFIXES = ("planned", "none")

MINIMUM_FINDING_ROWS = len(REQUIRED_FINDING_IDS)


@dataclass(frozen=True)
class FindingRow:
    """One row of the Gap_Register findings table, keyed by column name."""

    line_number: int
    cells: dict[str, str]

    @property
    def finding_id(self) -> str:
        return self.cells["ID"]

    @property
    def status(self) -> str | None:
        match = STATUS_PATTERN.match(self.cells["Status"])
        return match.group(1) if match else None


def find_repository_root(start: Path) -> Path:
    """Return the nearest ancestor of `start` that contains `pyproject.toml`."""
    for candidate in (start, *start.parents):
        if (candidate / "pyproject.toml").is_file():
            return candidate
    raise FileNotFoundError(f"no pyproject.toml above {start}")


def _section_lines(text: str, heading: str) -> list[tuple[int, str]]:
    """Return the numbered lines between `heading` and the next level-2 heading."""
    lines = text.splitlines()
    start: int | None = None
    for index, line in enumerate(lines):
        if line.strip() == heading:
            start = index + 1
            break
    if start is None:
        return []
    section: list[tuple[int, str]] = []
    for index in range(start, len(lines)):
        if lines[index].startswith("## "):
            break
        section.append((index + 1, lines[index]))
    return section


def _split_cells(line: str) -> list[str]:
    inner = line.strip().removeprefix("|").removesuffix("|")
    return [cell.strip() for cell in CELL_SEPARATOR.split(inner)]


def parse_table(
    text: str, heading: str, columns: tuple[str, ...]
) -> tuple[list[FindingRow], list[str]]:
    """Parse the first table under `heading` whose header row equals `columns`.

    Returns the data rows and a list of structural violations (missing section, missing table,
    or rows with the wrong number of cells).
    """
    violations: list[str] = []
    section = _section_lines(text, heading)
    if not section:
        return [], [f"section {heading!r} not found"]

    header_index: int | None = None
    for position, (_, line) in enumerate(section):
        if line.lstrip().startswith("|") and tuple(_split_cells(line)) == columns:
            header_index = position
            break
    if header_index is None:
        return [], [f"no table with columns {columns} under {heading!r}"]

    rows: list[FindingRow] = []
    # Skip the header and the delimiter; record likely finding rows after an
    # interruption rather than silently treating the rest of the section as absent.
    table_ended = False
    for line_number, line in section[header_index + 2 :]:
        if not line.lstrip().startswith("|"):
            table_ended = True
            continue
        if table_ended:
            if columns == FINDINGS_COLUMNS:
                cells_after_end = _split_cells(line)
                if cells_after_end and FINDING_ID_PATTERN.fullmatch(cells_after_end[0]):
                    violations.append(f"line {line_number}: finding row outside the Findings table")
            continue
        cells = _split_cells(line)
        if len(cells) != len(columns):
            violations.append(
                f"line {line_number}: expected {len(columns)} cells, found {len(cells)}"
            )
            continue
        rows.append(FindingRow(line_number, dict(zip(columns, cells, strict=True))))
    return rows, violations


def _is_empty(cell: str) -> bool:
    return cell in {"", EMPTY_CELL}


def _names_written_test(cell: str) -> bool:
    return not _is_empty(cell) and not cell.lower().startswith(UNWRITTEN_TEST_PREFIXES)


def _check_row(row: FindingRow, escalations: list[FindingRow]) -> list[str]:
    where = f"line {row.line_number} ({row.finding_id or 'no ID'})"
    violations = [
        f"{where}: column {column!r} is blank; use {EMPTY_CELL!r}"
        for column, cell in row.cells.items()
        if cell == ""
    ]
    if not FINDING_ID_PATTERN.match(row.finding_id):
        violations.append(f"{where}: ID must match F-NN")
    if row.cells["Tier"] not in ALLOWED_TIERS:
        violations.append(f"{where}: tier {row.cells['Tier']!r} is not 1, 2, or 3")

    status = row.status
    if status not in ALLOWED_STATUSES:
        violations.append(f"{where}: status {row.cells['Status']!r} is not an allowed value")
        return violations

    if status == "NOT_REPRODUCED":
        if not _names_written_test(row.cells["Regression test"]):
            violations.append(f"{where}: NOT_REPRODUCED row must name the regression test")
        if _is_empty(row.cells["Evidence"]):
            violations.append(f"{where}: NOT_REPRODUCED row must give the reason in Evidence")
    elif status == "FIXED":
        if not _names_written_test(row.cells["Regression test"]):
            violations.append(f"{where}: FIXED row must name the regression test")
        if _is_empty(row.cells["Gate counts"]) or not re.search(r"\d", row.cells["Gate counts"]):
            violations.append(f"{where}: FIXED row must record the gate output counts")
        if not ISO_DATE_PATTERN.search(row.cells["Date"]):
            violations.append(f"{where}: FIXED row must record the run date as YYYY-MM-DD")
    elif status == "ESCALATED":
        matching = [
            entry
            for entry in escalations
            if entry.cells["ID"] == row.finding_id or row.finding_id in entry.cells["Item"]
        ]
        if not matching:
            violations.append(f"{where}: ESCALATED row has no entry in the escalation table")
        elif all(_is_empty(entry.cells["Decision required"]) for entry in matching):
            violations.append(f"{where}: escalation entry must state the decision required")
    return violations


def check_gap_register(text: str) -> tuple[list[FindingRow], list[str]]:
    """Return the parsed finding rows and every governance violation found in `text`."""
    findings, violations = parse_table(text, FINDINGS_HEADING, FINDINGS_COLUMNS)
    escalations, escalation_violations = parse_table(text, ESCALATIONS_HEADING, ESCALATION_COLUMNS)
    violations.extend(escalation_violations)

    seen: set[str] = set()
    for row in findings:
        if row.finding_id in seen:
            violations.append(f"line {row.line_number}: duplicate finding ID {row.finding_id}")
        seen.add(row.finding_id)
        violations.extend(_check_row(row, escalations))

    violations.extend(
        f"required finding {finding_id} is missing"
        for finding_id in REQUIRED_FINDING_IDS
        if finding_id not in seen
    )
    return findings, violations


# --- Tests against the committed Gap_Register -------------------------------------------------

GAP_REGISTER_PATH = (
    find_repository_root(Path(__file__).resolve()) / "docs" / "engineering" / "gap-register.md"
)


def test_gap_register_satisfies_governance_rules() -> None:
    """The committed Gap_Register meets Requirements 2.1, 2.3, 2.4, and 2.5."""
    findings, violations = check_gap_register(GAP_REGISTER_PATH.read_text(encoding="utf-8"))

    assert violations == []
    # Guard against a parser that silently matches nothing.
    assert len(findings) >= MINIMUM_FINDING_ROWS


def test_gap_register_lists_findings_f01_to_f18() -> None:
    findings, _ = check_gap_register(GAP_REGISTER_PATH.read_text(encoding="utf-8"))

    listed = {row.finding_id for row in findings}
    assert set(REQUIRED_FINDING_IDS) <= listed


# --- Self-tests: the checker rejects malformed registers --------------------------------------

_ESCALATION_TABLE = (
    "## Escalated items\n\n"
    "| ID | Item | Decision required | Options and trade-offs | Blocked requirements"
    " | Status | Date |\n"
    "| --- | --- | --- | --- | --- | --- | --- |\n"
)


def _register(extra_rows: list[str], escalation_rows: list[str] | None = None) -> str:
    """Build an in-memory register with F-01 to F-18 as valid OPEN rows plus `extra_rows`."""
    open_rows = [
        f"| {finding_id} | 1 | Title | `api/app.py` | `OPEN` | Code-reading | — | — | — |"
        for finding_id in REQUIRED_FINDING_IDS
    ]
    findings_table = "\n".join(
        [
            "## Findings",
            "",
            "| " + " | ".join(FINDINGS_COLUMNS) + " |",
            "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
            *open_rows,
            *extra_rows,
        ]
    )
    return (
        f"# Gap Register\n\n{findings_table}\n\n"
        f"{_ESCALATION_TABLE}{''.join(row + chr(10) for row in escalation_rows or [])}"
    )


def test_checker_accepts_well_formed_sample() -> None:
    sample = _register(
        [
            "| F-40 | 1 | T | L | `FIXED` | E | `test_f40.py` | 980 passed, 0 failed | 2026-05-01 |",
            "| F-41 | 2 | T | L | `NOT_REPRODUCED` | Test passed: guarded by X | `test_f41.py`"
            " | — | 2026-05-01 |",
            "| F-42 | 1 | T | L | `ESCALATED` | E | — | — | — |",
        ],
        ["| F-42 | Hosting | Choose a hosting target | A or B | 14.1 | OPEN | 2026-05-01 |"],
    )

    findings, violations = check_gap_register(sample)

    assert violations == []
    assert len(findings) == MINIMUM_FINDING_ROWS + 3


def test_checker_accepts_three_digit_findings_and_detects_hidden_rows() -> None:
    row = "| F-100 | 1 | T | L | `FIXED` | E | `test_f100.py` | 1 passed | 2026-12-06 |"
    findings, violations = check_gap_register(_register([row]))
    assert violations == []
    assert findings[-1].finding_id == "F-100"
    _, hidden = check_gap_register(_register(["", row]))
    assert any("finding row outside the Findings table" in item for item in hidden)


def test_checker_rejects_fixed_row_without_gate_counts() -> None:
    sample = _register(["| F-40 | 1 | T | L | `FIXED` | E | `test_f40.py` | — | 2026-05-01 |"])

    _, violations = check_gap_register(sample)

    assert violations == ["line 25 (F-40): FIXED row must record the gate output counts"]


def test_checker_rejects_finding_rows_after_table_interruption() -> None:
    for separator in ("", "Accidental text separating findings"):
        sample = _register([separator, "| F-40 | 1 | T | L | `FIXED` | E | — | — | — |"])

        _, violations = check_gap_register(sample)

        assert any("finding row outside the Findings table" in item for item in violations)


def test_checker_rejects_duplicate_hidden_after_table_interruption() -> None:
    sample = _register(["", "| F-05 | 1 | T | L | `OPEN` | E | — | — | — |"])

    _, violations = check_gap_register(sample)

    assert any("finding row outside the Findings table" in item for item in violations)


def test_checker_rejects_fixed_row_without_test_or_date() -> None:
    sample = _register(
        ["| F-40 | 1 | T | L | `FIXED` | E | planned: `test_f40.py` | 980 passed | — |"]
    )

    _, violations = check_gap_register(sample)

    assert violations == [
        "line 25 (F-40): FIXED row must name the regression test",
        "line 25 (F-40): FIXED row must record the run date as YYYY-MM-DD",
    ]


def test_checker_rejects_not_reproduced_row_without_reason() -> None:
    sample = _register(["| F-40 | 1 | T | L | `NOT_REPRODUCED` | — | — | — | — |"])

    _, violations = check_gap_register(sample)

    assert violations == [
        "line 25 (F-40): NOT_REPRODUCED row must name the regression test",
        "line 25 (F-40): NOT_REPRODUCED row must give the reason in Evidence",
    ]


def test_checker_rejects_escalated_row_without_escalation_entry() -> None:
    sample = _register(["| F-40 | 1 | T | L | `ESCALATED` | E | — | — | — |"])

    _, violations = check_gap_register(sample)

    assert violations == ["line 25 (F-40): ESCALATED row has no entry in the escalation table"]


def test_checker_rejects_escalation_entry_without_decision() -> None:
    sample = _register(
        ["| F-40 | 1 | T | L | `ESCALATED` | E | — | — | — |"],
        ["| F-40 | Hosting | — | A or B | 14.1 | OPEN | 2026-05-01 |"],
    )

    _, violations = check_gap_register(sample)

    assert violations == ["line 25 (F-40): escalation entry must state the decision required"]


def test_checker_rejects_bad_id_tier_status_and_duplicates() -> None:
    sample = _register(
        [
            "| F-1 | 4 | T | L | `DONE` | E | — | — | — |",
            "| F-05 | 1 | T | L | `OPEN` | E | — | — | — |",
        ]
    )

    _, violations = check_gap_register(sample)

    assert violations == [
        "line 25 (F-1): ID must match F-NN",
        "line 25 (F-1): tier '4' is not 1, 2, or 3",
        "line 25 (F-1): status '`DONE`' is not an allowed value",
        "line 26: duplicate finding ID F-05",
    ]


def test_checker_rejects_missing_required_finding_and_missing_table() -> None:
    without_f07 = _register([]).replace(
        "| F-07 | 1 | Title | `api/app.py` | `OPEN` | Code-reading | — | — | — |\n", ""
    )

    _, violations = check_gap_register(without_f07)
    _, no_table_violations = check_gap_register("# Gap Register\n\nNo tables here.\n")

    assert violations == ["required finding F-07 is missing"]
    assert no_table_violations[:2] == [
        "section '## Findings' not found",
        "section '## Escalated items' not found",
    ]
    assert len(no_table_violations) == 2 + len(REQUIRED_FINDING_IDS)


# --- Wave B Governance Extensions (Requirements 11.1, 11.3, 11.5, 11.6, 18.1, 29.2, 29.4) ------

REQUIRED_ESCALATION_IDS = tuple(f"ESC-{number:02d}" for number in range(1, 10))
REQUIRED_PROTOCOL_FILES = ("acp.md", "ap2.md", "x402.md", "uap.md")
ALLOWED_CONFORMANCE_LEVELS = (
    "adapter prototype",
    "experimental internal format",
    "aligned with",
    "tested against",
)
ALLOWED_STANDARDS_RELATIONSHIPS = frozenset(
    {"designed for", "aligned with", "tested against", "certified by"}
)
REQUIRED_ASI_IDS = tuple(f"ASI{number:02d}" for number in range(1, 11))
ALLOWED_ASVS_STATUSES = frozenset({"REQUIRED", "IMPLEMENTED", "TESTED", "VERIFIED", "EXCEPTION"})
REQUIRED_ASVS_CHAPTERS = tuple(f"V{number}" for number in range(1, 18))

STANDARDS_COLUMNS = (
    "Standard",
    "Version Checked",
    "Date Checked",
    "Relationship",
    "Evidence in Repository",
    "Verified Test Suite / Document",
)
ASI_COLUMNS = (
    "ID",
    "Risk Category",
    "Control",
    "Status",
    "Test File & Function",
    "Notes / Documented Gap",
)
ASVS_MAPPING_COLUMNS = (
    "Requirement ID",
    "ASVS 5.0.0 Chapter & Control Summary",
    "Target Level",
    "Status",
    "Codebase Implementation Evidence",
    "Test File & Function (`tested against`)",
)

TEST_REF_PATTERN = re.compile(r"(apps/api/tests/[A-Za-z0-9_./-]+\.py)::([A-Za-z0-9_:]+)")
FORBIDDEN_REPORT_WORDS = re.compile(r"\b(certified|compliant|production-ready)\b", re.IGNORECASE)


def _collect_test_functions(file_path: Path) -> set[str]:
    """Return AST-collectable `test_*` function names and `Class::test_*` pairs in `file_path`."""
    tree = ast.parse(file_path.read_text(encoding="utf-8"), filename=str(file_path))
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith(
            "test_"
        ):
            names.add(node.name)
        elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
            for item in node.body:
                if isinstance(
                    item, (ast.FunctionDef, ast.AsyncFunctionDef)
                ) and item.name.startswith("test_"):
                    names.add(item.name)
                    names.add(f"{node.name}::{item.name}")
    return names


def _verify_test_references(cell: str, repo_root: Path, context: str) -> list[str]:
    """Ensure `cell` cites >= 1 existing pytest file and AST-collectable `test_*` function."""
    matches = TEST_REF_PATTERN.findall(cell)
    if not matches:
        return [f"{context}: 'tested against' claim must cite <test_file.py>::<test_func>"]
    violations: list[str] = []
    for rel_path, func_name in matches:
        target = repo_root / rel_path
        if not target.is_file():
            violations.append(f"{context}: cited test file {rel_path!r} does not exist")
            continue
        collectable = _collect_test_functions(target)
        if func_name not in collectable:
            violations.append(
                f"{context}: cited test {func_name!r} is not collectable in {rel_path!r}"
            )
    return violations


def check_escalations(text: str) -> tuple[list[FindingRow], list[str]]:
    """Validate ESC-01..ESC-09 and all rows in `## Escalated items` (Requirement 29.2)."""
    rows, violations = parse_table(text, ESCALATIONS_HEADING, ESCALATION_COLUMNS)
    seen_ids: set[str] = set()
    for row in rows:
        row_id = row.cells["ID"]
        where = f"line {row.line_number} ({row_id or 'no ID'})"
        if row_id in seen_ids:
            violations.append(f"{where}: duplicate escalation ID {row_id}")
        seen_ids.add(row_id)
        for col, val in row.cells.items():
            if _is_empty(val):
                violations.append(f"{where}: escalation column {col!r} must not be empty")
        if row.status != "ESCALATED":
            violations.append(f"{where}: escalation Status must be `ESCALATED`")
        if not ISO_DATE_PATTERN.search(row.cells["Date"]):
            violations.append(f"{where}: escalation Date must be YYYY-MM-DD")

    for required_id in REQUIRED_ESCALATION_IDS:
        if required_id not in seen_ids:
            violations.append(f"required escalation {required_id} is missing")
    return rows, violations


def check_protocol_docs(docs_by_name: dict[str, str]) -> list[str]:
    """Validate `docs/protocols/*.md` required metadata and unsupported parts (Req 18.1)."""
    violations: list[str] = []
    for filename in REQUIRED_PROTOCOL_FILES:
        if filename not in docs_by_name:
            violations.append(f"protocol doc {filename!r} is missing")
            continue
        text = docs_by_name[filename]
        if not re.search(r"\*\*Target Specification\*\*:\s*\S+", text):
            violations.append(f"{filename}: missing non-empty Target Specification")
        if not re.search(r"\*\*(Target Spec Release|Spec Version)\*\*:\s*\S+", text):
            violations.append(f"{filename}: missing version/release checked")
        date_match = re.search(r"\*\*Date Checked\*\*:\s*([^\r\n]+)", text)
        if not date_match or not ISO_DATE_PATTERN.search(date_match.group(1)):
            violations.append(f"{filename}: missing Date Checked YYYY-MM-DD")
        conf_match = re.search(r"Conformance Level:\s*`([^`]+)`", text)
        if not conf_match or conf_match.group(1) not in ALLOWED_CONFORMANCE_LEVELS:
            violations.append(f"{filename}: missing valid Conformance Level")
        unsupported_section = _section_lines(text, "## 3. Unsupported Parts & Boundaries")
        if not unsupported_section:
            unsupported_section = _section_lines(text, "## 3. Scope Limits & Unsupported Parts")
        if not unsupported_section or not any(
            line.lstrip().startswith("- ") for _, line in unsupported_section
        ):
            violations.append(f"{filename}: missing unsupported parts section with bullet items")
    return violations


def check_standards_matrix(text: str, repo_root: Path) -> list[str]:
    """Validate Standards Matrix version/date, ASI01..ASI10, and collectable tests (Req 11.1/3/6)."""
    rows, violations = parse_table(text, "## Current Standards Mapping", STANDARDS_COLUMNS)
    if not rows and not violations:
        violations.append("Standards Matrix: no rows parsed")
    for row in rows:
        std = row.cells["Standard"]
        where = f"standards line {row.line_number} ({std})"
        if _is_empty(row.cells["Version Checked"]):
            violations.append(f"{where}: Version Checked is empty")
        if not ISO_DATE_PATTERN.search(row.cells["Date Checked"]):
            violations.append(f"{where}: Date Checked must be YYYY-MM-DD")
        rel_clean = row.cells["Relationship"].replace("*", "").strip().lower()
        if rel_clean not in ALLOWED_STANDARDS_RELATIONSHIPS:
            violations.append(f"{where}: invalid Relationship {row.cells['Relationship']!r}")
        if rel_clean == "tested against":
            violations.extend(
                _verify_test_references(
                    row.cells["Verified Test Suite / Document"], repo_root, where
                )
            )

    asi_heading = "## OWASP Top 10 for Agentic Applications (2026) — ASI01 to ASI10 Mapping"
    asi_rows, asi_violations = parse_table(text, asi_heading, ASI_COLUMNS)
    violations.extend(asi_violations)
    seen_asi: set[str] = set()
    for row in asi_rows:
        asi_id = row.cells["ID"].replace("*", "").strip()
        seen_asi.add(asi_id)
        where = f"ASI line {row.line_number} ({asi_id})"
        status_clean = row.cells["Status"].replace("*", "").strip().lower()
        if status_clean == "tested against":
            violations.extend(
                _verify_test_references(row.cells["Test File & Function"], repo_root, where)
            )
    for req_asi in REQUIRED_ASI_IDS:
        if req_asi not in seen_asi:
            violations.append(f"Standards Matrix: missing agentic risk entry {req_asi}")
    return violations


def parse_asvs_verification_yaml(text: str) -> tuple[dict[str, str], list[dict[str, object]]]:
    """Deterministic line parser for `security/asvs/verification.yaml` without PyYAML."""
    header: dict[str, str] = {}
    chapters: list[dict[str, object]] = []
    current: dict[str, object] | None = None
    in_tests = False
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("- id:"):
            if current is not None:
                chapters.append(current)
            val = stripped.split(":", 1)[1].strip().strip('"').strip("'")
            current = {"id": val, "tests": []}
            in_tests = False
        elif current is not None and stripped == "tests:":
            in_tests = True
        elif current is not None and in_tests and stripped.startswith("- "):
            tests_list = current["tests"]
            assert isinstance(tests_list, list)
            tests_list.append(stripped[2:].strip().strip('"').strip("'"))
        elif current is not None and ":" in stripped:
            in_tests = False
            key, val = stripped.split(":", 1)
            current[key.strip()] = val.strip().strip('"').strip("'")
        elif ":" in stripped and current is None and stripped != "chapters:":
            key, val = stripped.split(":", 1)
            header[key.strip()] = val.strip().strip('"').strip("'")
    if current is not None:
        chapters.append(current)
    return header, chapters


def check_asvs_and_threat_model(
    asvs_mapping_text: str,
    verification_yaml_text: str,
    threat_model_text: str,
    repo_root: Path,
) -> list[str]:
    """Validate ASVS 5.0.0 mapping, verification.yaml, and Threat Model claims (Req 11.4-11.6)."""
    violations: list[str] = []
    header, chapters = parse_asvs_verification_yaml(verification_yaml_text)
    if header.get("asvs_version") != "5.0.0":
        violations.append(f"verification.yaml: expected asvs_version '5.0.0', got {header!r}")
    if not ISO_DATE_PATTERN.search(header.get("verified_date", "")):
        violations.append("verification.yaml: verified_date must be YYYY-MM-DD")

    seen_yaml_chapters: set[str] = set()
    for ch in chapters:
        ch_id = str(ch.get("id", ""))
        seen_yaml_chapters.add(ch_id)
        status = str(ch.get("status", ""))
        if status not in ALLOWED_ASVS_STATUSES:
            violations.append(f"verification.yaml ({ch_id}): invalid status {status!r}")
        tests = ch.get("tests", [])
        assert isinstance(tests, list)
        if not tests:
            violations.append(f"verification.yaml ({ch_id}): no tests listed")
        for test_path in tests:
            if not (repo_root / str(test_path)).is_file():
                violations.append(f"verification.yaml ({ch_id}): missing file {test_path!r}")
    for req_ch in REQUIRED_ASVS_CHAPTERS:
        if req_ch not in seen_yaml_chapters:
            violations.append(f"verification.yaml: missing chapter {req_ch}")

    asvs_rows, asvs_violations = parse_table(
        asvs_mapping_text,
        "## 2. Master Chapter-by-Chapter Verification Mapping (V1\u2013V17)",
        ASVS_MAPPING_COLUMNS,
    )
    violations.extend(asvs_violations)
    seen_map_chapters: set[str] = set()
    for row in asvs_rows:
        req_id = row.cells["Requirement ID"].replace("*", "").strip()
        chapter_prefix = req_id.split(".", 1)[0]
        seen_map_chapters.add(chapter_prefix)
        status_clean = row.cells["Status"].strip("`").strip()
        where = f"ASVS mapping line {row.line_number} ({req_id})"
        if status_clean not in ALLOWED_ASVS_STATUSES:
            violations.append(f"{where}: invalid status {row.cells['Status']!r}")
        if status_clean in {"VERIFIED", "TESTED"}:
            violations.extend(
                _verify_test_references(
                    row.cells["Test File & Function (`tested against`)"], repo_root, where
                )
            )
    for req_ch in REQUIRED_ASVS_CHAPTERS:
        if req_ch not in seen_map_chapters:
            violations.append(f"ASVS 5.0.0 mapping: missing chapter {req_ch}")

    if "JwtTokenValidator" not in threat_model_text or "DPoP" not in threat_model_text:
        violations.append("Threat Model: must describe JwtTokenValidator and DPoP auth")
    if "9 fields" not in threat_model_text and "9-field" not in threat_model_text:
        violations.append("Threat Model: must state 9-field ADR-0007 approval binding")
    for line_no, line in enumerate(threat_model_text.splitlines(), start=1):
        if line.lstrip().startswith("- **Verification Evidence (`tested against`)**:"):
            violations.extend(
                _verify_test_references(line, repo_root, f"Threat Model line {line_no}")
            )
    return violations


def check_gap_closure_report(text: str) -> list[str]:
    """Validate per-tier report structure and absence of forbidden words (Requirement 29.4)."""
    violations: list[str] = []
    for match in FORBIDDEN_REPORT_WORDS.finditer(text):
        violations.append(f"gap-closure-report.md contains forbidden claim word {match.group(0)!r}")

    tier_headings = (
        ("Tier 1", "## 2. Tier 1 — Security-Critical Defects & Bug Hunt"),
        ("Tier 2", "## 3. Tier 2 — Production Capability Gaps"),
        ("Tier 3", "## 4. Tier 3 — Real-World Data Validation"),
    )
    for tier_label, heading in tier_headings:
        section_lines = _section_lines(text, heading)
        if not section_lines:
            violations.append(f"gap-closure-report.md: missing section {heading!r}")
            continue
        section_text = "\n".join(line for _, line in section_lines)
        for required_phrase in ("Fixed with Evidence", "Not Reproduced", "Escalated"):
            if required_phrase not in section_text:
                violations.append(
                    f"gap-closure-report.md ({tier_label}): missing '{required_phrase}' subsection"
                )
    return violations


# --- Repository Tests for Wave B Governance Documents -----------------------------------------


def test_escalations_satisfy_requirement_29_2() -> None:
    repo_root = find_repository_root(Path(__file__).resolve())
    text = (repo_root / "docs" / "engineering" / "gap-register.md").read_text(encoding="utf-8")
    rows, violations = check_escalations(text)

    assert violations == []
    assert len(rows) >= len(REQUIRED_ESCALATION_IDS)


def test_protocol_docs_satisfy_requirement_18_1() -> None:
    repo_root = find_repository_root(Path(__file__).resolve())
    proto_dir = repo_root / "docs" / "protocols"
    docs_by_name = {
        name: (proto_dir / name).read_text(encoding="utf-8")
        for name in REQUIRED_PROTOCOL_FILES
        if (proto_dir / name).is_file()
    }

    assert check_protocol_docs(docs_by_name) == []


def test_standards_matrix_satisfies_requirements_11_1_3_6() -> None:
    repo_root = find_repository_root(Path(__file__).resolve())
    text = (repo_root / "docs" / "security" / "standards-matrix.md").read_text(encoding="utf-8")

    assert check_standards_matrix(text, repo_root) == []


def test_asvs_and_threat_model_satisfy_requirements_11_4_5_6() -> None:
    repo_root = find_repository_root(Path(__file__).resolve())
    asvs_map = (repo_root / "docs" / "security" / "asvs-5.0.0-mapping.md").read_text(
        encoding="utf-8"
    )
    ver_yaml = (repo_root / "security" / "asvs" / "verification.yaml").read_text(encoding="utf-8")
    threat_model = (repo_root / "docs" / "threat-model" / "threat-model.md").read_text(
        encoding="utf-8"
    )

    assert check_asvs_and_threat_model(asvs_map, ver_yaml, threat_model, repo_root) == []


def test_gap_closure_report_satisfies_requirement_29_4() -> None:
    repo_root = find_repository_root(Path(__file__).resolve())
    report = (repo_root / "docs" / "engineering" / "gap-closure-report.md").read_text(
        encoding="utf-8"
    )

    assert check_gap_closure_report(report) == []


# --- Self-tests for Wave B Governance Checkers ------------------------------------------------


def test_escalation_checker_rejects_incomplete_or_missing_esc() -> None:
    sample = f"{_ESCALATION_TABLE}| ESC-01 | Hosting | — | Options | Req 14 | `OPEN` | TBD |\n"
    _, violations = check_escalations(sample)

    assert any("Decision required" in v for v in violations)
    assert any("Status must be `ESCALATED`" in v for v in violations)
    assert any("Date must be YYYY-MM-DD" in v for v in violations)
    assert any("required escalation ESC-09 is missing" in v for v in violations)


def test_protocol_checker_rejects_missing_metadata_and_unsupported_section() -> None:
    malformed = {
        "acp.md": "# ACP\n> **Document Status**: Conformance Level: `unknown`\n",
        "ap2.md": "# AP2\n",
    }
    violations = check_protocol_docs(malformed)

    assert any("acp.md: missing non-empty Target Specification" in v for v in violations)
    assert any("acp.md: missing valid Conformance Level" in v for v in violations)
    assert any("protocol doc 'x402.md' is missing" in v for v in violations)


def test_standards_checker_rejects_uncollectable_test_and_missing_asi() -> None:
    repo_root = find_repository_root(Path(__file__).resolve())
    bad_matrix = (
        "## Current Standards Mapping\n\n"
        "| Standard | Version Checked | Date Checked | Relationship | Evidence in Repository"
        " | Verified Test Suite / Document |\n"
        "|---|---|---|---|---|---|\n"
        "| Foo | — | bad-date | **tested against** | E | "
        "`apps/api/tests/unit/test_money.py::test_nonexistent_fn_xyz` |\n\n"
        "## OWASP Top 10 for Agentic Applications (2026) — ASI01 to ASI10 Mapping\n\n"
        "| ID | Risk Category | Control | Status | Test File & Function"
        " | Notes / Documented Gap |\n"
        "|---|---|---|---|---|---|\n"
        "| **ASI01** | Goal Hijack | C | **tested against** | `no_test_ref` | — |\n"
    )
    violations = check_standards_matrix(bad_matrix, repo_root)

    assert any("Version Checked is empty" in v for v in violations)
    assert any("Date Checked must be YYYY-MM-DD" in v for v in violations)
    assert any("not collectable" in v for v in violations)
    assert any("must cite <test_file.py>::<test_func>" in v for v in violations)
    assert any("missing agentic risk entry ASI10" in v for v in violations)


def test_asvs_checker_rejects_bad_version_and_missing_test_file() -> None:
    repo_root = find_repository_root(Path(__file__).resolve())
    bad_yaml = (
        'asvs_version: "4.0.3"\n'
        'verified_date: "unknown"\n'
        "chapters:\n"
        '  - id: "V1"\n'
        '    status: "DONE"\n'
        "    tests:\n"
        '      - "apps/api/tests/nonexistent_test_file.py"\n'
    )
    violations = check_asvs_and_threat_model("no table", bad_yaml, "empty threat model", repo_root)

    assert any("expected asvs_version '5.0.0'" in v for v in violations)
    assert any("invalid status 'DONE'" in v for v in violations)
    assert any("missing file 'apps/api/tests/nonexistent_test_file.py'" in v for v in violations)
    assert any("JwtTokenValidator" in v for v in violations)
    assert any("9-field ADR-0007" in v for v in violations)


def test_report_checker_rejects_forbidden_words_and_missing_tiers() -> None:
    bad_report = (
        "# Report\n\n"
        "## 2. Tier 1 — Security-Critical Defects & Bug Hunt\n"
        "This system is certified, PCI compliant, and production-ready.\n"
    )
    violations = check_gap_closure_report(bad_report)

    assert any("forbidden claim word 'certified'" in v for v in violations)
    assert any("forbidden claim word 'compliant'" in v for v in violations)
    assert any("forbidden claim word 'production-ready'" in v for v in violations)
    assert any("missing 'Fixed with Evidence' subsection" in v for v in violations)
    assert any("missing section '## 3. Tier 2" in v for v in violations)
