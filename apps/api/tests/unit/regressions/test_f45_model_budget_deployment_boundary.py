"""F-45: the allowed documentation closure must state the model-budget deployment boundary."""

from __future__ import annotations

from pathlib import Path


def test_model_budget_deployment_boundary_is_documented() -> None:
    repo_root = Path(__file__).resolve().parents[5]
    limitations = (repo_root / "docs" / "engineering" / "known-limitations.md").read_text(
        encoding="utf-8"
    )

    assert "**Model Budget Deployment Boundary**" in limitations
    assert "process-local" in limitations
    assert "single gateway process" in limitations
    assert "shared atomic ledger" in limitations
    assert "never grant financial authority" in limitations
    assert "restart resets" in limitations

    register = (repo_root / "docs" / "engineering" / "gap-register.md").read_text(encoding="utf-8")
    f45_rows = [line for line in register.splitlines() if line.startswith("| F-45 |")]
    assert len(f45_rows) == 1
    assert "known-limitations" in f45_rows[0]
