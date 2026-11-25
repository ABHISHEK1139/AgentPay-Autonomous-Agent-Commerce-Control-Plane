"""Property 26: Discovery Currencies Equal Configuration (§18.8, §18.10, Requirement 18.10).

Verifies:
1. Discovery endpoints (/.well-known/agent-commerce, /.well-known/agent-capability.json,
   /.well-known/agent-configuration) report currencies equal to the configured
   AGENTPAY_SUPPORTED_CURRENCIES validated against CurrencyRegistry.
2. Hardcoded 'currency': 'INR' and 'minor_unit': 'paise' are removed from payments block.
3. protocols reports structured list of 4 objects with conformance_level, spec_version, spec_url.
4. legacy_routes reports 4 paths labelled 'experimental internal format'.
"""

from __future__ import annotations

import hypothesis.strategies as st
from hypothesis import given, settings

from agentpay.api.app import ApiTestClient
from agentpay.api.factory import create_app
from agentpay.config.config import AppConfig, Environment
from agentpay.domain.currencies import CurrencyRegistry

# Sample valid currencies from registry
_valid_registry_currencies = ["USD", "EUR", "INR", "GBP", "JPY", "CAD", "AUD", "SGD"]


@given(
    selected_currencies=st.lists(
        st.sampled_from(_valid_registry_currencies),
        min_size=1,
        max_size=5,
        unique=True,
    )
)
@settings(max_examples=30)
def test_discovery_currencies_match_configuration(selected_currencies: list[str]) -> None:
    cfg = AppConfig(
        environment=Environment.LOCAL,
        supported_currencies=tuple(selected_currencies),
    )
    app = create_app(cfg)
    client = ApiTestClient(app)

    status_code, body = client.get("/.well-known/agent-commerce")
    assert status_code == 200

    # 1. Currencies match configured validated currencies
    assert "currencies" in body
    expected_currencies = [c for c in selected_currencies if CurrencyRegistry.is_supported(c)]
    assert body["currencies"] == expected_currencies

    # 2. Hardcoded INR / paise removed from payments
    assert "payments" in body
    assert "currency" not in body["payments"]
    assert "minor_unit" not in body["payments"]

    # 3. protocols is list of 4 structured protocol objects
    assert "protocols" in body
    assert isinstance(body["protocols"], list)
    assert len(body["protocols"]) == 4
    proto_names = {p["name"] for p in body["protocols"]}
    assert proto_names == {"ACP", "AP2", "x402", "UAP"}
    for p in body["protocols"]:
        assert "name" in p
        assert "conformance_level" in p
        assert "spec_version" in p
        assert "spec_url" in p
        if p["name"] == "UAP":
            assert p["conformance_level"] == "experimental internal format"
        else:
            assert p["conformance_level"] == "adapter prototype"

    # 4. legacy_routes is present with 4 legacy paths
    assert "legacy_routes" in body
    assert len(body["legacy_routes"]) == 4
    for legacy in body["legacy_routes"]:
        assert legacy["conformance_level"] == "experimental internal format"
        assert legacy["path"].startswith("/api/v1/protocols/")


def test_discovery_endpoints_aliases_identical() -> None:
    cfg = AppConfig(environment=Environment.LOCAL, supported_currencies=("USD", "EUR"))
    app = create_app(cfg)
    client = ApiTestClient(app)

    s1, b1 = client.get("/.well-known/agent-commerce")
    s2, b2 = client.get("/.well-known/agent-capability.json")
    s3, b3 = client.get("/.well-known/agent-configuration")

    assert s1 == 200 and s2 == 200 and s3 == 200
    assert b1 == b2 == b3
