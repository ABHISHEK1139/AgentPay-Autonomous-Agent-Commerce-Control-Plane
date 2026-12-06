"""OpenAPI 3.2.0 Specification Document Builder (§12, §15, Req 15.1, 15.2, 15.3, 15.4, 15.5, ADR-0014, F-11).

Builds a fully conforming OpenAPI 3.2 specification from the canonical ROUTES table
and component schemas.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from agentpay.api.openapi.components import (
    COMPONENTS_SCHEMAS,
    RATE_LIMIT_HEADERS,
    RESPONSES,
    SECURITY_SCHEMES,
)
from agentpay.api.routes import ROUTES, RouteTable

_CACHED_SPEC: dict[str, Any] | None = None
_BODY_PURCHASE_ROUTES = frozenset(
    {
        "protocol_ap2_mandates",
        "protocol_ap2_payments",
        "protocol_uap_rpc",
        "protocol_uap_messages",
        "protocol_x402_pay",
        "protocol_x402_challenge",
    }
)


def build_openapi_spec(route_table: RouteTable = ROUTES) -> dict[str, Any]:
    """Generates a complete, validated OpenAPI 3.2.0 dictionary from the route table."""
    paths: dict[str, dict[str, Any]] = {}

    for path_template, route_specs in route_table.routes_by_path().items():
        path_item: dict[str, Any] = {}
        for route in route_specs:
            method_lower = route.method.lower()

            # 1. Operation parameters
            parameters: list[dict[str, Any]] = []

            # Path parameters from {param} in path_template
            for param in re.findall(r"\{([a-zA-Z0-9_]+)\}", path_template):
                parameters.append(
                    {
                        "name": param,
                        "in": "path",
                        "required": True,
                        "schema": {"type": "string"},
                        "description": f"URL path parameter '{param}'",
                    }
                )

            # Header idempotency parameter
            if route.idempotency == "header":
                parameters.append(
                    {
                        "name": "Idempotency-Key",
                        "in": "header",
                        "required": False,
                        "schema": {"type": "string"},
                        "description": "Unique client idempotency token (§42)",
                    }
                )

            # Catalog search query parameter
            if route.route_id == "catalog_search":
                parameters.append(
                    {
                        "name": "q",
                        "in": "query",
                        "required": False,
                        "schema": {"type": "string"},
                        "description": "Catalog search query string",
                    }
                )

            # 2. Security requirements
            security: list[dict[str, list[str]]] = []
            if route.auth == "public":
                security = []
            elif route.auth == "bearer":
                scopes = sorted(route.required_scopes)
                security = [{"bearerAuth": scopes}, {"dpop": scopes}]
            elif route.auth == "signature":
                if "razorpay" in path_template:
                    security = [{"razorpaySignature": []}]
                elif "stripe" in path_template:
                    security = [{"stripeSignature": []}]
                else:
                    security = [{"apiKey": []}]

            # 3. Request body
            request_body: dict[str, Any] | None = None
            if route.request_schema:
                request_body = {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": {"$ref": f"#/components/schemas/{route.request_schema}"}
                        }
                    },
                }

            # 4. Response definitions
            responses: dict[str, Any] = {}
            for status_code, schema_name in route.responses.items():
                if status_code == 429:
                    responses["429"] = {"$ref": "#/components/responses/429"}
                else:
                    responses[str(status_code)] = {
                        "description": f"HTTP {status_code} response",
                        "content": {
                            "application/json": {
                                "schema": {"$ref": f"#/components/schemas/{schema_name}"}
                            }
                        },
                    }
                    if status_code == 409 and (
                        route.idempotency == "header" or route.route_id in _BODY_PURCHASE_ROUTES
                    ):
                        responses["409"]["description"] = (
                            "Conflicting request, or IDEMPOTENCY_IN_PROGRESS while the "
                            "same purchase execution is owned by another handler. "
                            "Retry the identical request; never create a new payment key "
                            "to bypass an uncertain execution."
                        )
                        responses["409"]["headers"] = {
                            "Retry-After": {
                                "description": "Seconds before retrying an in-progress request.",
                                "schema": {"type": "integer", "minimum": 1},
                            }
                        }

            # If rate-limited route, ensure 429 response is declared with rate limit headers
            if route.rate_limit_class is not None and "429" not in responses:
                responses["429"] = {"$ref": "#/components/responses/429"}

            operation: dict[str, Any] = {
                "operationId": route.route_id,
                "summary": route.summary,
                "description": route.description or route.summary,
                "tags": list(route.tags),
                "security": security,
                "parameters": parameters,
                "responses": responses,
                "x-idempotency": route.idempotency,
                "x-rate-limit-class": route.rate_limit_class,
                "x-auth-mode": route.auth,
                "x-required-scopes": sorted(route.required_scopes),
            }
            if request_body is not None:
                operation["requestBody"] = request_body

            path_item[method_lower] = operation

        paths[path_template] = path_item

    return {
        "openapi": "3.2.0",
        "info": {
            "title": "AgentPay API",
            "version": "1.0.0",
            "description": "AgentPay Autonomous Agent Commerce Control Plane API (§15)",
        },
        "servers": [{"url": "/"}],
        "paths": paths,
        "components": {
            "schemas": COMPONENTS_SCHEMAS,
            "securitySchemes": SECURITY_SCHEMES,
            "headers": RATE_LIMIT_HEADERS,
            "responses": RESPONSES,
        },
    }


def get_openapi_spec() -> dict[str, Any]:
    """Returns the cached OpenAPI specification document."""
    global _CACHED_SPEC
    if _CACHED_SPEC is None:
        _CACHED_SPEC = build_openapi_spec(ROUTES)
    return _CACHED_SPEC


def write_committed_openapi_spec(out_path: Path) -> None:
    """Writes the formatted OpenAPI document to disk."""
    spec = build_openapi_spec(ROUTES)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(spec, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


__all__ = [
    "build_openapi_spec",
    "get_openapi_spec",
    "write_committed_openapi_spec",
]
