"""Property 11: Response Conformance and Error Envelopes (§12, §13, Req 10.2, 10.3, 10.8, 15.5, F-11).

Feature: Route gating and error envelope conformance across arbitrary requests.

Invariants:
- Unsupported methods on registered paths return HTTP 405 with 'Allow' header.
- Non-existent routes return HTTP 404 with 'ENDPOINT_NOT_FOUND'.
- Mutating non-object bodies return HTTP 400 (webhooks) or 422 (other mutating routes).
- Zero stack traces or file paths leaked in error responses.
"""

from __future__ import annotations

import json

from hypothesis import given, settings
from hypothesis import strategies as st

from agentpay.api.factory import create_app
from agentpay.api.routes import ROUTES
from agentpay.config.config import AppConfig, Environment

_APP = create_app(AppConfig(environment=Environment.LOCAL))

ALL_REGISTERED_PATHS = list(ROUTES.routes_by_path().keys())


@given(
    path_template=st.sampled_from(ALL_REGISTERED_PATHS),
    unsupported_method=st.sampled_from(["OPTIONS", "TRACE", "CONNECT", "PURGE", "VIEW"]),
)
@settings(max_examples=100)
def test_property_11_unsupported_methods_return_405(
    path_template: str,
    unsupported_method: str,
) -> None:
    # Resolve any placeholder {id}
    concrete_path = (
        path_template.replace("{product_id}", "prod_test")
        .replace("{cart_id}", "cart_test")
        .replace("{approval_id}", "appr_test")
        .replace("{tool_name}", "echo")
    )
    resp = _APP.handle_request(unsupported_method, concrete_path, {})
    assert resp.status_code == 405
    assert resp.body["error"]["code"] == "METHOD_NOT_ALLOWED"
    assert "allow" in resp.headers
    assert len(resp.headers["allow"]) > 0


@given(
    random_path=st.from_regex(r"^/api/v1/unknown_[a-z0-9]{6,12}$"),
    method=st.sampled_from(["GET", "POST", "PUT", "DELETE", "PATCH"]),
)
@settings(max_examples=50)
def test_property_11_unknown_paths_return_404(
    random_path: str,
    method: str,
) -> None:
    resp = _APP.handle_request(method, random_path, {})
    assert resp.status_code == 404
    assert resp.body["error"]["code"] == "ENDPOINT_NOT_FOUND"
    assert "error" in resp.body
    assert "request_id" in resp.body["error"]


@given(
    path=st.sampled_from(
        [
            "/agent/carts",
            "/api/v1/actions",
            "/agent/actions",
            "/api/v1/emergency/pause",
        ]
    ),
    non_object_body=st.one_of(
        st.integers(),
        st.floats(allow_nan=False, allow_infinity=False),
        st.text(max_size=50),
        st.lists(st.integers(), max_size=5),
        st.booleans(),
    ),
)
@settings(max_examples=50)
def test_property_11_mutating_non_object_bodies_return_422(
    path: str,
    non_object_body: object,
) -> None:
    headers = {"Content-Type": "application/json"}
    resp = _APP.handle_request(
        "POST",
        path,
        headers,
        body=non_object_body,
        raw_body=json.dumps(non_object_body).encode("utf-8"),
    )
    assert resp.status_code == 422
    assert resp.body["error"]["code"] == "INVALID_REQUEST_BODY"
    # Never leak internal file paths
    body_str = json.dumps(resp.body)
    assert "platfrom" not in body_str
    assert "Traceback" not in body_str


@given(
    webhook_path=st.sampled_from(
        [
            "/api/v1/webhooks/payments",
            "/api/v1/webhooks/razorpay",
            "/api/v1/webhooks/stripe",
        ]
    ),
    non_object_body=st.one_of(
        st.integers(),
        st.floats(allow_nan=False, allow_infinity=False),
        st.text(max_size=50),
        st.lists(st.integers(), max_size=5),
    ),
)
@settings(max_examples=50)
def test_property_11_webhook_non_object_bodies_return_400(
    webhook_path: str,
    non_object_body: object,
) -> None:
    headers = {"Content-Type": "application/json"}
    resp = _APP.handle_request(
        "POST",
        webhook_path,
        headers,
        body=non_object_body,
        raw_body=json.dumps(non_object_body).encode("utf-8"),
    )
    assert resp.status_code == 400
    assert resp.body["error"]["code"] == "INVALID_PAYLOAD"
