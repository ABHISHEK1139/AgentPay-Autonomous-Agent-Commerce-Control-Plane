from __future__ import annotations

import ast
from pathlib import Path

SOURCE_ROOT = Path(__file__).resolve().parents[2] / "src" / "agentpay"
DOMAIN_PACKAGE = SOURCE_ROOT / "domain"
APPLICATION_PACKAGE = SOURCE_ROOT / "application"

FORBIDDEN_IN_DOMAIN = frozenset(
    {
        "fastapi",
        "starlette",
        "sqlalchemy",
        "alembic",
        "redis",
        "httpx",
        "aiohttp",
        "requests",
        "razorpay",
        "openai",
        "anthropic",
        "pydantic",
        "sqlmodel",
        "agentpay.api",
        "agentpay.application",
        "agentpay.infrastructure",
        "agentpay.adapters",
        "agentpay.ai",
        "agentpay.security",
        "agentpay.workers",
    }
)

FORBIDDEN_IN_APPLICATION = frozenset(
    {
        "agentpay.adapters",
        "agentpay.infrastructure",
        "agentpay.api",
    }
)


def python_files(package_root: Path) -> list[Path]:
    return sorted(package_root.rglob("*.py"))


def imported_modules(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            modules.add(node.module)
    return modules


def forbidden_imports(path: Path) -> set[str]:
    found: set[str] = set()
    for module in imported_modules(path):
        root = module.split(".")[0]
        # Prefix match: `import agentpay.infrastructure.db` must be caught,
        # not just `from agentpay.infrastructure import db`.
        is_forbidden = (
            module in FORBIDDEN_IN_DOMAIN
            or root in FORBIDDEN_IN_DOMAIN
            or any(
                module == forbidden or module.startswith(forbidden + ".")
                for forbidden in FORBIDDEN_IN_DOMAIN
            )
        )
        if is_forbidden:
            found.add(module)
    # Dynamic imports (`__import__`, `importlib.import_module`) are invisible
    # to static `Import`/`ImportFrom` scans; flag string literals that name a
    # forbidden module so the domain cannot launder a framework import.
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            func_name = ""
            if isinstance(func, ast.Name):
                func_name = func.id
            elif isinstance(func, ast.Attribute):
                func_name = func.attr
            if func_name in ("__import__", "import_module") and node.args:
                arg = node.args[0]
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    module = arg.value
                    if module in FORBIDDEN_IN_DOMAIN or any(
                        module == forbidden or module.startswith(forbidden + ".")
                        for forbidden in FORBIDDEN_IN_DOMAIN
                    ):
                        found.add(module)
    return found


def relative_imports_escaping_domain(path: Path) -> set[str]:
    """A level-1 relative import stays in the current package; level >= 2 climbs out of domain."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    escaping: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.level >= 2:
            escaping.add("." * node.level + (node.module or ""))
    return escaping


def forbidden_application_imports(path: Path) -> set[str]:
    found: set[str] = set()
    for module in imported_modules(path):
        root = module.split(".")[0]
        is_forbidden = (
            module in FORBIDDEN_IN_APPLICATION
            or root in FORBIDDEN_IN_APPLICATION
            or any(
                module == forbidden or module.startswith(forbidden + ".")
                for forbidden in FORBIDDEN_IN_APPLICATION
            )
        )
        if is_forbidden:
            found.add(module)
    # Dynamic imports (__import__, importlib.import_module)
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            func_name = ""
            if isinstance(func, ast.Name):
                func_name = func.id
            elif isinstance(func, ast.Attribute):
                func_name = func.attr
            if func_name in ("__import__", "import_module") and node.args:
                arg = node.args[0]
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    module = arg.value
                    if module in FORBIDDEN_IN_APPLICATION or any(
                        module == forbidden or module.startswith(forbidden + ".")
                        for forbidden in FORBIDDEN_IN_APPLICATION
                    ):
                        found.add(module)
    return found


def test_domain_layer_is_discoverable() -> None:
    assert DOMAIN_PACKAGE.is_dir(), "the domain package moved; update SOURCE_ROOT in this test"


def test_application_layer_is_discoverable() -> None:
    assert APPLICATION_PACKAGE.is_dir(), (
        "the application package moved; update SOURCE_ROOT in this test"
    )


def test_domain_layer_imports_no_framework_or_outer_layer() -> None:
    violations = {
        str(path.relative_to(SOURCE_ROOT)): sorted(forbidden_imports(path))
        for path in python_files(DOMAIN_PACKAGE)
        if forbidden_imports(path)
    }
    assert not violations, f"domain must stay technology-agnostic: {violations}"


def test_application_layer_imports_no_adapters_infrastructure_or_api() -> None:
    violations = {
        str(path.relative_to(SOURCE_ROOT)): sorted(forbidden_application_imports(path))
        for path in python_files(APPLICATION_PACKAGE)
        if forbidden_application_imports(path)
    }
    assert not violations, (
        f"application layer must not depend on outer adapters, infrastructure, or api: {violations}"
    )


def test_domain_layer_does_not_import_relative_modules_outside_domain() -> None:
    violations = {
        str(path.relative_to(SOURCE_ROOT)): sorted(relative_imports_escaping_domain(path))
        for path in python_files(DOMAIN_PACKAGE)
        if relative_imports_escaping_domain(path)
    }
    assert not violations, violations


def test_every_source_file_is_valid_python_and_annotated() -> None:
    untyped: list[str] = []
    for path in python_files(SOURCE_ROOT):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if (
                isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                and node.returns is None
                and node.name != "__init__"
            ):
                untyped.append(f"{path.relative_to(SOURCE_ROOT)}::{node.name}")
    assert not untyped, f"missing return annotations: {untyped}"


def test_boundary_checker_actually_catches_a_forbidden_import(tmp_path: Path) -> None:
    """Guards the guard: a checker that silently passes everything is worse than none."""
    offender = tmp_path / "bad_domain_module.py"
    offender.write_text("import fastapi\nfrom sqlalchemy import select\n", encoding="utf-8")
    assert forbidden_imports(offender) == {"fastapi", "sqlalchemy"}

    offender.write_text("from agentpay.infrastructure import db\n", encoding="utf-8")
    assert forbidden_imports(offender) == {"agentpay.infrastructure"}

    # Dotted submodule form must also be caught (prefix match).
    offender.write_text("import agentpay.infrastructure.database.models\n", encoding="utf-8")
    assert forbidden_imports(offender) == {"agentpay.infrastructure.database.models"}

    offender.write_text('import importlib\nimportlib.import_module("fastapi")\n', encoding="utf-8")
    assert forbidden_imports(offender) == {"fastapi"}


def test_boundary_checker_allows_the_imports_the_domain_actually_needs(tmp_path: Path) -> None:
    compliant = tmp_path / "good_domain_module.py"
    compliant.write_text(
        "from __future__ import annotations\n"
        "from dataclasses import dataclass\n"
        "from agentpay.domain.money import Money\n"
        "from .errors import DomainError\n",
        encoding="utf-8",
    )
    assert forbidden_imports(compliant) == set()
    assert relative_imports_escaping_domain(compliant) == set()


def test_boundary_checker_catches_a_relative_import_that_climbs_out_of_domain(
    tmp_path: Path,
) -> None:
    offender = tmp_path / "escaping_module.py"
    offender.write_text("from ..infrastructure import db\n", encoding="utf-8")
    assert relative_imports_escaping_domain(offender) == {"..infrastructure"}


def test_application_boundary_checker_actually_catches_forbidden_imports(
    tmp_path: Path,
) -> None:
    """Guards the application boundary checker: verify it catches adapters, infrastructure, and api."""
    offender = tmp_path / "bad_application_module.py"
    offender.write_text(
        "from agentpay.adapters.in_memory.payment_repository import InMemoryPaymentRepository\n"
        "from agentpay.infrastructure.database.models import OrderModel\n"
        "import agentpay.api.app\n",
        encoding="utf-8",
    )
    assert forbidden_application_imports(offender) == {
        "agentpay.adapters.in_memory.payment_repository",
        "agentpay.infrastructure.database.models",
        "agentpay.api.app",
    }

    offender.write_text(
        'import importlib\nimportlib.import_module("agentpay.adapters")\n', encoding="utf-8"
    )
    assert forbidden_application_imports(offender) == {"agentpay.adapters"}


def test_application_boundary_checker_allows_valid_application_imports(
    tmp_path: Path,
) -> None:
    compliant = tmp_path / "good_application_module.py"
    compliant.write_text(
        "from __future__ import annotations\n"
        "from agentpay.domain.money import Money\n"
        "from agentpay.application.ports.payment_port import PaymentRepository\n",
        encoding="utf-8",
    )
    assert forbidden_application_imports(compliant) == set()


FORBIDDEN_CURRENCY_DEFAULTS = frozenset({"INR", "₹", "USD", "$", "EUR", "€", "GBP", "£"})


def check_rate_limiter_classes(path: Path) -> list[str]:
    violations: list[str] = []
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and (
            node.name.endswith("RateLimiter") or "RateLimiter" in node.name
        ):
            violations.append(node.name)
    return violations


def check_currency_defaults(path: Path) -> list[str]:
    violations: list[str] = []
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for default in node.args.defaults + [d for d in node.args.kw_defaults if d is not None]:
                if (
                    isinstance(default, ast.Constant)
                    and isinstance(default.value, str)
                    and default.value in FORBIDDEN_CURRENCY_DEFAULTS
                ):
                    violations.append(f"{node.name} default={default.value}")
        elif (
            isinstance(node, ast.AnnAssign)
            and node.value is not None
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
            and node.value.value in FORBIDDEN_CURRENCY_DEFAULTS
        ):
            violations.append(f"field default={node.value.value}")
    return violations


def test_no_rate_limiter_implementation_in_domain() -> None:
    """Requirement 13.6 (§10): Domain package must not contain rate-limiter implementation classes."""
    violations: dict[str, list[str]] = {}
    for path in python_files(DOMAIN_PACKAGE):
        found = check_rate_limiter_classes(path)
        if found:
            violations[str(path.relative_to(SOURCE_ROOT))] = found
    assert not violations, f"Rate-limiter implementation classes found in domain: {violations}"


def test_no_default_currency_literals_in_domain() -> None:
    """Requirement 1.3 (§122, §123): Domain must not use hard-coded currency codes or symbols as defaults."""
    violations: dict[str, list[str]] = {}
    for path in python_files(DOMAIN_PACKAGE):
        if path.name == "currencies.py":
            continue
        found = check_currency_defaults(path)
        if found:
            violations[str(path.relative_to(SOURCE_ROOT))] = found
    assert not violations, f"Default currency literals found in domain: {violations}"


def test_rate_limiter_checker_catches_domain_implementation(tmp_path: Path) -> None:
    offender = tmp_path / "bad_limiter.py"
    offender.write_text("class InMemoryRateLimiter:\n    pass\n", encoding="utf-8")
    assert check_rate_limiter_classes(offender) == ["InMemoryRateLimiter"]


def test_currency_default_checker_catches_defaults(tmp_path: Path) -> None:
    offender = tmp_path / "bad_currency.py"
    offender.write_text(
        'def make_money(currency: str = "INR") -> None:\n    pass\n', encoding="utf-8"
    )
    assert check_currency_defaults(offender) == ["make_money default=INR"]
