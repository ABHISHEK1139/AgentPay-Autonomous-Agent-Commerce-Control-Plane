"""Unit tests for the live test harness (Task 37.5, Req 23.5, 28.1)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

import live.conftest as live_conftest
import live.test_razorpay_live as razorpay_live
from agentpay.adapters.razorpay_sandbox_provider import RazorpaySandboxProvider
from live.results_writer import OBSERVATION_STATEMENT, write_live_results


def test_check_agentpay_run_live_skips_when_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    """Live harness skips execution cleanly when AGENTPAY_RUN_LIVE is unset or not '1'."""
    check_fn = getattr(
        live_conftest.check_agentpay_run_live,
        "__wrapped__",
        getattr(
            live_conftest, "check_agentpay_run_live_env", live_conftest.check_agentpay_run_live
        ),
    )

    monkeypatch.delenv("AGENTPAY_RUN_LIVE", raising=False)
    with pytest.raises(pytest.skip.Exception) as exc_info:
        check_fn()
    assert "AGENTPAY_RUN_LIVE=1 not set in environment" in str(exc_info.value)

    monkeypatch.setenv("AGENTPAY_RUN_LIVE", "0")
    with pytest.raises(pytest.skip.Exception) as exc_info:
        check_fn()
    assert "AGENTPAY_RUN_LIVE=1 not set in environment" in str(exc_info.value)

    monkeypatch.setenv("AGENTPAY_RUN_LIVE", "1")
    # Does not raise when set to 1
    check_fn()


@pytest.mark.parametrize(
    "scenario",
    ["test_razorpay_sandbox_live_api_order_and_query", "test_razorpay_live_e2e_flow"],
)
def test_razorpay_live_scenarios_accept_unpaid_created_orders(
    scenario: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Exercise the opt-in harness offline so skipped cases cannot invent authorization."""
    monkeypatch.setattr(
        razorpay_live,
        "require_razorpay_live_env",
        lambda: ("rzp_test_harness", "synthetic_key_secret", "synthetic_webhook_secret"),
    )
    requests: list[tuple[str, str]] = []
    order: dict[str, Any] = {}

    def request(
        self: RazorpaySandboxProvider,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        requests.append((method, path))
        if method == "POST":
            assert path == "/orders"
            assert payload is not None
            assert len(payload["receipt"]) <= 40
            order.update(payload, id="order_offline_harness", status="created")
        else:
            assert method == "GET"
            assert path == "/orders/order_offline_harness"
        return 200, dict(order)

    monkeypatch.setattr(RazorpaySandboxProvider, "_request", request)

    def write_temporary_results(suite: str, results: dict[str, Any]) -> Path:
        return write_live_results(suite, results, results_dir=tmp_path)

    monkeypatch.setattr(razorpay_live, "write_live_results", write_temporary_results)
    getattr(razorpay_live, scenario)()
    assert requests.count(("POST", "/orders")) == 1
    assert len(requests) >= 2
    if scenario == "test_razorpay_live_e2e_flow":
        report_path = next(tmp_path.glob("razorpay-*.json"))
        report = json.loads(report_path.read_text(encoding="utf-8"))["results"]
        assert report["scope"] == "adapter_order_submission_and_status_queries"
        assert "control_plane_purchase_completion" in report["not_verified"]
        assert "provider_side_idempotency" in report["not_verified"]
        assert report["steps"]["create_order"]["payment_status"] == "CREATED"
        assert report["steps"]["status_confirmation"]["queried_status"] == "CREATED"
        assert report["steps"]["local_webhook_check"]["payload_origin"] == "synthetic_local_fixture"
        assert "timeout_reconciliation_no_duplicate" not in report["steps"]


def test_require_razorpay_live_env_names_missing_vars(monkeypatch: pytest.MonkeyPatch) -> None:
    """Razorpay live env helper skips naming the exact missing or invalid variable (Req 23.5)."""
    # 1. Missing RAZORPAY_KEY_ID
    monkeypatch.delenv("RAZORPAY_KEY_ID", raising=False)
    monkeypatch.setenv("RAZORPAY_KEY_SECRET", "sec_123")
    monkeypatch.setenv("RAZORPAY_WEBHOOK_SECRET", "whsec_123")
    with pytest.raises(pytest.skip.Exception) as exc_info:
        live_conftest.require_razorpay_live_env()
    assert "RAZORPAY_KEY_ID" in str(exc_info.value)

    # 2. Key ID without rzp_test_ prefix
    monkeypatch.setenv("RAZORPAY_KEY_ID", "rzp_live_abc")
    with pytest.raises(pytest.skip.Exception) as exc_info:
        live_conftest.require_razorpay_live_env()
    assert "rzp_test_" in str(exc_info.value)

    # 3. Missing RAZORPAY_KEY_SECRET
    monkeypatch.setenv("RAZORPAY_KEY_ID", "rzp_test_12345")
    monkeypatch.delenv("RAZORPAY_KEY_SECRET", raising=False)
    with pytest.raises(pytest.skip.Exception) as exc_info:
        live_conftest.require_razorpay_live_env()
    assert "RAZORPAY_KEY_SECRET" in str(exc_info.value)

    # 4. Missing RAZORPAY_WEBHOOK_SECRET
    monkeypatch.setenv("RAZORPAY_KEY_SECRET", "sec_valid_123")
    monkeypatch.delenv("RAZORPAY_WEBHOOK_SECRET", raising=False)
    with pytest.raises(pytest.skip.Exception) as exc_info:
        live_conftest.require_razorpay_live_env()
    assert "RAZORPAY_WEBHOOK_SECRET" in str(exc_info.value)

    # 5. All valid
    monkeypatch.setenv("RAZORPAY_WEBHOOK_SECRET", "whsec_valid_123")
    k_id, k_sec, wh_sec = live_conftest.require_razorpay_live_env()
    assert k_id == "rzp_test_12345"
    assert k_sec == "sec_valid_123"
    assert wh_sec == "whsec_valid_123"


def test_require_stripe_live_env_names_missing_vars(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stripe live env helper skips naming the exact missing or prohibited variable (Req 24.4, 28.1)."""
    # 1. Missing STRIPE_API_KEY
    monkeypatch.delenv("STRIPE_API_KEY", raising=False)
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_123")
    with pytest.raises(pytest.skip.Exception) as exc_info:
        live_conftest.require_stripe_live_env()
    assert "STRIPE_API_KEY" in str(exc_info.value)

    # 2. Live key prefix prohibited
    monkeypatch.setenv("STRIPE_API_KEY", "sk_live_123456789")
    with pytest.raises(pytest.skip.Exception) as exc_info:
        live_conftest.require_stripe_live_env()
    assert "live prefix is prohibited" in str(exc_info.value)

    # 3. Key ID without sk_test_ prefix
    monkeypatch.setenv("STRIPE_API_KEY", "invalid_prefix_key")
    with pytest.raises(pytest.skip.Exception) as exc_info:
        live_conftest.require_stripe_live_env()
    assert "sk_test_" in str(exc_info.value)

    # 4. Missing STRIPE_WEBHOOK_SECRET
    monkeypatch.setenv("STRIPE_API_KEY", "sk_test_valid_key_123")
    monkeypatch.delenv("STRIPE_WEBHOOK_SECRET", raising=False)
    with pytest.raises(pytest.skip.Exception) as exc_info:
        live_conftest.require_stripe_live_env()
    assert "STRIPE_WEBHOOK_SECRET" in str(exc_info.value)

    # 5. All valid
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_valid_123")
    api_k, wh_sec = live_conftest.require_stripe_live_env()
    assert api_k == "sk_test_valid_key_123"
    assert wh_sec == "whsec_valid_123"


def test_require_model_live_env_names_missing_vars(monkeypatch: pytest.MonkeyPatch) -> None:
    """Model live env helper skips naming the missing provider variables when unconfigured (Req 27.1)."""
    monkeypatch.delenv("OLLAMA_BASE_URL", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.delenv("ORCAROUTER_API_KEY", raising=False)

    with pytest.raises(pytest.skip.Exception) as exc_info:
        live_conftest.require_model_live_env()
    msg = str(exc_info.value)
    assert "OLLAMA_BASE_URL" in msg
    assert "OPENROUTER_API_KEY" in msg
    assert "ORCAROUTER_API_KEY" in msg

    # Configured Ollama
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    cfg = live_conftest.require_model_live_env()
    assert cfg.get("ollama") == "http://127.0.0.1:11434/v1"

    # Configured OpenRouter
    monkeypatch.delenv("OLLAMA_BASE_URL", raising=False)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-live-test-key")
    cfg = live_conftest.require_model_live_env()
    assert cfg.get("openrouter") == "sk-or-v1-live-test-key"

    # Configured OrcaRouter
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setenv("ORCAROUTER_API_KEY", "sk-orca-live-test-key")
    cfg = live_conftest.require_model_live_env()
    assert cfg.get("orcarouter") == "sk-orca-live-test-key"

    # Placeholder model keys are rejected
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-placeholder-value")
    monkeypatch.setenv("ORCAROUTER_API_KEY", "sk-PLACEHOLDER-value")
    with pytest.raises(pytest.skip.Exception):
        live_conftest.require_model_live_env()


def test_results_writer_redaction_and_observation_statement(tmp_path: Path) -> None:
    """Results writer redacts secrets and Luhn card numbers, and includes mandatory disclaimer (Req 23.6, 28.1)."""
    sensitive_payload: dict[str, Any] = {
        "api_key": "sk_test_super_secret_value_12345",
        "whsec_live_key": "whsec_live_secret_value_98765",
        "stripe_api_key": "sk_test_stripe_compound_secret_54321",
        "provider_apikey": "apikey_compound_secret_67890",
        "secret": "webhook_raw_secret_token",
        "token": "bearer_auth_token_xyz",
        "card_number": "4532015112830366",  # Luhn-valid test card number
        "nested": {
            "password": "my_db_password_never_log",
            "cvv": "999",
            "ssl_private_key": "pem_private_key_material_abcde",
            "description": "Customer paid with card 4532015112830366 at checkout",
        },
        "safe_data": {
            "status": "PASS",
            "items_count": 3,
        },
    }

    results_file = write_live_results("test_suite", sensitive_payload, results_dir=tmp_path)
    assert results_file.exists()

    file_text = results_file.read_text(encoding="utf-8")
    parsed = json.loads(file_text)

    # 1. Observation statement is verbatim attached
    assert parsed["statement"] == OBSERVATION_STATEMENT
    assert "Observed live provider behavior without certification claims" in file_text
    assert (
        "Functional observations only; no claim of production quality or formal certification."
        in file_text
    )

    # 2. Date and suite are attached
    assert parsed["suite"] == "test_suite"
    assert "date" in parsed

    # 3. Redaction occurred
    assert "[REDACTED]" in file_text
    assert parsed["results"]["whsec_live_key"] == "[REDACTED]"
    assert parsed["results"]["stripe_api_key"] == "[REDACTED]"
    assert parsed["results"]["provider_apikey"] == "[REDACTED]"
    assert parsed["results"]["nested"]["ssl_private_key"] == "[REDACTED]"

    # 4. Zero sensitive values or card numbers leaked
    assert "sk_test_super_secret_value_12345" not in file_text
    assert "whsec_live_secret_value_98765" not in file_text
    assert "sk_test_stripe_compound_secret_54321" not in file_text
    assert "apikey_compound_secret_67890" not in file_text
    assert "webhook_raw_secret_token" not in file_text
    assert "bearer_auth_token_xyz" not in file_text
    assert "4532015112830366" not in file_text
    assert "my_db_password_never_log" not in file_text
    assert "999" not in file_text
    assert "pem_private_key_material_abcde" not in file_text

    # 5. Safe fields preserved
    assert parsed["results"]["safe_data"]["status"] == "PASS"
    assert parsed["results"]["safe_data"]["items_count"] == 3


def test_require_model_live_env_whitespace_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    """Whitespace-only model env vars are stripped and rejected via pytest.skip (Req 27.1)."""
    monkeypatch.setenv("OLLAMA_BASE_URL", "   \t\n  ")
    monkeypatch.setenv("OPENROUTER_API_KEY", "   ")
    monkeypatch.setenv("LLM_API_KEY", "   ")
    monkeypatch.setenv("ORCAROUTER_API_KEY", " \n ")

    with pytest.raises(pytest.skip.Exception):
        live_conftest.require_model_live_env()

    # Valid value with surrounding whitespace is trimmed cleanly
    monkeypatch.setenv("OLLAMA_BASE_URL", "  http://127.0.0.1:11434/v1  ")
    cfg = live_conftest.require_model_live_env()
    assert cfg == {"ollama": "http://127.0.0.1:11434/v1"}


def test_results_writer_redacts_inline_secrets_under_arbitrary_keys(tmp_path: Path) -> None:
    """write_live_results redacts Bearer/Basic auth, URL credentials, query params, and known keys in arbitrary fields."""
    canaries = [
        "sk-or-v1-live_secret_canary_abc123",
        "sk-orcarouter-live_secret_canary_def456",
        "sk-generic_openai_canary_1234567890abcdef",
        "sk_test_url_secret_canary_ghi789",
        "sk_live_prod_secret_canary_999",
        "tok_query_secret_canary_jkl012",
        "rzp_test_err_secret_canary_mno345",
        "rzp_live_err_secret_canary_pqr678",
        "whsec_webhook_canary_stu901",
        "dXNlcjpzdXBlcl9zZWNyZXRfcGFzc3dvcmQ=",
        "db_super_secret_password_xyz",
        "query_apikey_canary_111",
        "query_secret_canary_222",
        "query_access_token_canary_333",
        "query_key_canary_444",
    ]

    payload: dict[str, Any] = {
        "error": f"HTTP 401 with Authorization: Bearer {canaries[0]}",
        "detail": f"Upstream retry failed with bearer {canaries[1]} and {canaries[2]}",
        "upstream_line": f"Header Basic {canaries[9]} rejected",
        "request_url": (
            f"https://svc_user:{canaries[10]}@api.example.com:8443/v1/pay"
            f"?status=ok&idempotency_key=idem_safe_01&api_key={canaries[3]}"
            f"&token={canaries[5]}&apikey={canaries[11]}&secret={canaries[12]}"
            f"&access_token={canaries[13]}&key={canaries[14]}"
        ),
        "traceback": (
            "Traceback (most recent call last):\n"
            f'  File "gateway.py", line 42, in call\n'
            f"RuntimeError: razorpay {canaries[6]} / {canaries[7]} / stripe {canaries[4]} / wh {canaries[8]}"
        ),
        "safe_url_with_at": "https://example.com:8080/users/alice@example.com?mode=test",
        "nested_list": [
            f"Inline bearer {canaries[0]}",
            {"note": f"leaked key {canaries[8]}"},
        ],
    }

    results_file = write_live_results("canary_probe", payload, results_dir=tmp_path)
    file_text = results_file.read_text(encoding="utf-8")
    parsed = json.loads(file_text)

    for canary in canaries:
        assert canary not in file_text, f"Canary leaked into live results: {canary}"

    assert "Bearer [REDACTED]" in parsed["results"]["error"]
    assert "Basic [REDACTED]" in parsed["results"]["upstream_line"]
    assert (
        "https://[REDACTED]:[REDACTED]@api.example.com:8443/v1/pay"
        in parsed["results"]["request_url"]
    )
    assert "idempotency_key=idem_safe_01" in parsed["results"]["request_url"]
    assert "api_key=[REDACTED]" in parsed["results"]["request_url"]
    assert "token=[REDACTED]" in parsed["results"]["request_url"]
    assert "apikey=[REDACTED]" in parsed["results"]["request_url"]
    assert "secret=[REDACTED]" in parsed["results"]["request_url"]
    assert "access_token=[REDACTED]" in parsed["results"]["request_url"]
    assert "key=[REDACTED]" in parsed["results"]["request_url"]
    # Benign URL with port and '@' in path must not be corrupted
    assert (
        parsed["results"]["safe_url_with_at"]
        == "https://example.com:8080/users/alice@example.com?mode=test"
    )


def test_redact_recursive_containers_and_edge_cases() -> None:
    """redact() sanitizes strings recursively inside dicts, lists, tuples, sets, dataclasses, and exceptions."""
    from dataclasses import dataclass

    from agentpay.infrastructure.observability.redaction import redact

    @dataclass
    class ErrorEnvelope:
        detail: str
        api_key: str

    sample = {
        "tags": {"Bearer secret_in_set", "safe_tag"},
        "frozen": frozenset({"rzp_test_in_frozenset123"}),
        "pair": ("ok", "https://u:p@host.internal/x?token=tok_in_tuple"),
        "exc": RuntimeError("Failed with sk-or-v1-exc_secret_abc123"),
        "envelope": ErrorEnvelope(
            detail="Call failed for whsec_dataclass_secret_999",
            api_key="sk_test_dataclass_key",
        ),
    }

    sanitized = redact(sample)
    assert sanitized["tags"] == {"Bearer [REDACTED]", "safe_tag"}
    assert sanitized["frozen"] == frozenset({"[REDACTED]"})
    assert sanitized["pair"] == (
        "ok",
        "https://[REDACTED]:[REDACTED]@host.internal/x?token=[REDACTED]",
    )
    assert sanitized["exc"] == "Failed with [REDACTED]"
    assert sanitized["envelope"]["detail"] == "Call failed for [REDACTED]"
    assert sanitized["envelope"]["api_key"] == "[REDACTED]"
