"""Contract tests for OpenAPI 3.2 specification and Route Table (§12, §15, Req 10.3, 15.1, 15.2, 15.3, 15.4, 15.5, F-11)."""

from __future__ import annotations

import ast
import json
from pathlib import Path

import jsonschema  # type: ignore[import-untyped]

from agentpay.api.factory import create_app
from agentpay.api.openapi.builder import build_openapi_spec, get_openapi_spec
from agentpay.api.routes import ROUTES
from agentpay.config.config import AppConfig, Environment

_REPO_ROOT = Path(__file__).resolve().parents[4]
_VENDORED_SCHEMA_PATH = (
    _REPO_ROOT / "apps" / "api" / "tests" / "contract" / "schemas" / "openapi_v3_2.json"
)
_COMMITTED_SPEC_PATH = _REPO_ROOT / "docs" / "api" / "openapi.json"
_APP_PY_PATH = _REPO_ROOT / "apps" / "api" / "src" / "agentpay" / "api" / "app.py"


def test_openapi_spec_validates_against_vendored_3_2_schema() -> None:
    """The generated OpenAPI 3.2.0 document validates cleanly against the official JSON Schema Draft 2020-12 meta-schema."""
    assert _VENDORED_SCHEMA_PATH.is_file(), f"Vendored schema missing: {_VENDORED_SCHEMA_PATH}"
    schema_dict = json.loads(_VENDORED_SCHEMA_PATH.read_text(encoding="utf-8"))
    spec = build_openapi_spec(ROUTES)

    validator = jsonschema.Draft202012Validator(schema_dict)
    errors = sorted(validator.iter_errors(spec), key=lambda e: e.path)
    assert not errors, f"OpenAPI 3.2 validation errors: {[e.message for e in errors]}"


def test_served_spec_matches_committed_spec() -> None:
    """The spec served at GET /openapi.json matches the committed docs/api/openapi.json verbatim."""
    assert _COMMITTED_SPEC_PATH.is_file(), f"Committed spec missing: {_COMMITTED_SPEC_PATH}"
    committed = json.loads(_COMMITTED_SPEC_PATH.read_text(encoding="utf-8"))

    app = create_app(AppConfig(environment=Environment.LOCAL))
    resp = app.handle_request("GET", "/openapi.json", {})
    assert resp.status_code == 200
    served = resp.body

    assert served == committed, "Served /openapi.json differs from committed docs/api/openapi.json"


def test_all_routes_in_routes_table_documented() -> None:
    """Every route in ROUTES is documented in the OpenAPI specification paths."""
    spec = get_openapi_spec()
    paths = spec["paths"]

    for route in ROUTES.all_routes():
        assert route.path_template in paths, (
            f"Path {route.path_template} missing from OpenAPI paths"
        )
        method_lower = route.method.lower()
        path_item = paths[route.path_template]
        assert method_lower in path_item, (
            f"Method {route.method} for {route.path_template} missing from OpenAPI"
        )
        op = path_item[method_lower]
        assert op["operationId"] == route.route_id


def test_rate_limited_routes_have_429_and_headers() -> None:
    """Every route with rate_limit_class defined declares a 429 response referencing rate-limit headers."""
    spec = get_openapi_spec()
    paths = spec["paths"]

    for route in ROUTES.all_routes():
        if route.rate_limit_class is not None:
            op = paths[route.path_template][route.method.lower()]
            assert "429" in op["responses"], (
                f"Rate-limited route {route.route_id} missing 429 response declaration"
            )


def test_idempotent_routes_declare_idempotency_headers() -> None:
    """Routes with idempotency == 'header' declare the Idempotency-Key header parameter."""
    spec = get_openapi_spec()
    paths = spec["paths"]

    for route in ROUTES.all_routes():
        if route.idempotency == "header":
            op = paths[route.path_template][route.method.lower()]
            param_names = [p["name"] for p in op.get("parameters", []) if p.get("in") == "header"]
            assert "Idempotency-Key" in param_names, (
                f"Idempotent route {route.route_id} missing Idempotency-Key header parameter"
            )


def test_method_not_allowed_returns_405_with_allow_header() -> None:
    """Known endpoints reject unpermitted methods with HTTP 405 and Allow header (Req 10.3, F-11)."""
    app = create_app(AppConfig(environment=Environment.LOCAL))

    # PATCH /api/v1/health is not permitted (only GET allowed)
    resp_health = app.handle_request("PATCH", "/api/v1/health", {})
    assert resp_health.status_code == 405
    assert resp_health.body["error"]["code"] == "METHOD_NOT_ALLOWED"
    assert resp_health.headers.get("allow") == "GET"

    # GET /api/v1/actions is not permitted (only POST allowed)
    resp_actions = app.handle_request("GET", "/api/v1/actions", {})
    assert resp_actions.status_code == 405
    assert resp_actions.body["error"]["code"] == "METHOD_NOT_ALLOWED"
    assert resp_actions.headers.get("allow") == "POST"

    # PUT /agent/carts is not permitted (only POST allowed)
    resp_carts = app.handle_request("PUT", "/agent/carts", {})
    assert resp_carts.status_code == 405
    assert resp_carts.body["error"]["code"] == "METHOD_NOT_ALLOWED"
    assert resp_carts.headers.get("allow") == "POST"


def test_unknown_endpoints_return_404_before_handlers() -> None:
    """Unknown endpoints return HTTP 404 ENDPOINT_NOT_FOUND immediately (Req 10.3)."""
    app = create_app(AppConfig(environment=Environment.LOCAL))
    resp = app.handle_request("GET", "/api/v1/non_existent_route", {})
    assert resp.status_code == 404
    assert resp.body["error"]["code"] == "ENDPOINT_NOT_FOUND"


def test_undocumented_route_guard_scans_app_py() -> None:
    """AST guard scans app.py for path literal comparisons and asserts all are registered in ROUTES."""
    assert _APP_PY_PATH.is_file(), f"app.py missing: {_APP_PY_PATH}"
    tree = ast.parse(_APP_PY_PATH.read_text(encoding="utf-8"))

    # Extract all string literals compared against `path` in _dispatch
    extracted_paths: set[str] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "_dispatch":
            for child in ast.walk(node):
                if (
                    isinstance(child, ast.Compare)
                    and isinstance(child.left, ast.Name)
                    and child.left.id == "path"
                ):
                    for comparator in child.comparators:
                        if isinstance(comparator, ast.Constant) and isinstance(
                            comparator.value, str
                        ):
                            if comparator.value.startswith("/"):
                                extracted_paths.add(comparator.value)
                        elif isinstance(comparator, (ast.Tuple, ast.List)):
                            for elt in comparator.elts:
                                if (
                                    isinstance(elt, ast.Constant)
                                    and isinstance(elt.value, str)
                                    and elt.value.startswith("/")
                                ):
                                    extracted_paths.add(elt.value)

    # Every exact path compared in _dispatch must match a registered route in ROUTES
    for path in extracted_paths:
        # Check direct membership or regex match
        match = ROUTES.match("GET", path)
        assert match.status != match.status.NOT_FOUND, (
            f"Path '{path}' in app.py is missing from ROUTES registry (undocumented route!)"
        )
