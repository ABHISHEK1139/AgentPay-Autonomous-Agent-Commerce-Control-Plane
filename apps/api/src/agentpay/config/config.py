"""Validated, Immutable Application Configuration for AgentPay (§11, §12, §151, AP-005).

Provides centralized, fail-closed configuration parsing and validation:
- Enforces explicit runtime modes (local, development, sandbox, production).
- Enforces strict live-payment prohibition under MVP (§151).
- Validates credentials on startup in sandbox mode, failing fast on placeholder values.
- Controls demo data seeding to prevent 2099-expiry accounts in non-local environments.
- Generates safe capability summaries for diagnostics with zero secret leakage.
"""

from __future__ import annotations

import contextlib
import json
import math
import os
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import Any, Final


class ConfigError(Exception):
    """Base exception for AgentPay configuration errors."""

    code = "CONFIG_ERROR"


class ConfigValidationError(ConfigError):
    """Raised when application configuration fails validation (§11, §151)."""

    code = "CONFIG_VALIDATION_ERROR"


class LivePaymentDisabledError(ConfigValidationError):
    """Raised when live payment provider is requested while prohibited (§151)."""

    code = "LIVE_PAYMENTS_DISABLED"


class Environment(StrEnum):
    LOCAL = "local"
    DEVELOPMENT = "development"
    SANDBOX = "sandbox"
    PRODUCTION = "production"


class PaymentProviderType(StrEnum):
    MOCK = "mock"
    IN_MEMORY_RAZORPAY = "in_memory_razorpay"
    IN_MEMORY_STRIPE = "in_memory_stripe"
    RAZORPAY_SANDBOX = "razorpay_sandbox"
    RAZORPAY = "razorpay"
    STRIPE = "stripe"
    STRIPE_TEST_MODE = "stripe_test_mode"


PROVIDER_IMPLEMENTATION_NAMES: Final[dict[PaymentProviderType, str]] = {
    PaymentProviderType.MOCK: "MockPaymentProvider",
    PaymentProviderType.IN_MEMORY_RAZORPAY: "InMemoryRazorpaySimulator",
    PaymentProviderType.IN_MEMORY_STRIPE: "InMemoryStripeSimulator",
    PaymentProviderType.RAZORPAY_SANDBOX: "RazorpaySandboxProvider",
    PaymentProviderType.RAZORPAY: "InMemoryRazorpaySimulator",
    PaymentProviderType.STRIPE_TEST_MODE: "StripeTestModeProvider",
    PaymentProviderType.STRIPE: "StripeTestModeProvider",
}


class DecisionEngineType(StrEnum):
    MOCK = "mock"
    MODEL_GATEWAY = "model_gateway"
    ORCAROUTER = "orcarouter"
    OPENAI_COMPATIBLE = "openai_compatible"
    OPENROUTER = "openrouter"
    JEV = "jev"


PLACEHOLDER_SUBSTRINGS: Final[tuple[str, ...]] = (
    "placeholder",
    "change_me",
    "changeme",
    "your_key",
    "your_secret",
    "dummy",
    "sample",
    "replace_me",
    "test_key",
    "test_secret",
    "xxx",
    "0000",
)


def is_placeholder_secret(value: str | None) -> bool:
    """Return True if value is None, whitespace-only, or contains a placeholder substring."""
    if not value or not value.strip():
        return True
    val_lower = value.strip().lower()
    return any(p in val_lower for p in PLACEHOLDER_SUBSTRINGS)


def _parse_bool(val: str | None, default: bool = False) -> bool:
    """Parse string representation of boolean safely."""
    if val is None:
        return default
    return val.strip().lower() in ("true", "1", "yes", "on")


def _parse_positive_float(val: str | None, default: float, name: str) -> float:
    if val is None or not val.strip():
        return default
    try:
        parsed = float(val)
    except ValueError as exc:
        raise ConfigValidationError(f"{name} must be a positive finite number") from exc
    if not math.isfinite(parsed) or parsed <= 0:
        raise ConfigValidationError(f"{name} must be a positive finite number")
    return parsed


@dataclass(frozen=True, slots=True)
class AppConfig:
    """Immutable, validated configuration for the AgentPay control plane (§11, §12, AP-005)."""

    environment: Environment = Environment.LOCAL
    payment_provider: PaymentProviderType = PaymentProviderType.MOCK
    decision_engine: DecisionEngineType = DecisionEngineType.MOCK
    database_url: str | None = None
    seed_demo_data: bool = True
    allow_unsafe_demo_seed: bool = False
    tenant_id: str = "tenant_01"

    # Razorpay credentials
    razorpay_key_id: str | None = None
    razorpay_key_secret: str | None = None
    # NOTE: no default value on purpose. A publicly-known default webhook secret
    # would let anyone forge provider webhooks; sandbox/production fail closed
    # when this is unset (see __post_init__ rule 7).
    razorpay_webhook_secret: str | None = None

    # Stripe credentials
    stripe_api_key: str | None = None
    stripe_webhook_secret: str | None = None

    # Generic Webhook credentials (ADR-0008, Req 5.1)
    generic_webhook_secret: str | None = None

    # Security & Observability
    require_observability_auth: bool = True
    log_level: str = "INFO"
    trusted_proxies: tuple[str, ...] = ()
    x402_signing_secret: str | None = None
    supported_currencies: tuple[str, ...] = ("INR", "USD", "EUR", "GBP")
    x402_asset_map: dict[str, str] = field(default_factory=dict)
    ap2_trust_anchors: dict[str, tuple[Any, ...]] = field(default_factory=dict)
    webhook_dedup_cache_max: int = 100_000
    cors_allowed_origins: tuple[str, ...] = (
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "http://localhost:5173",
        "http://127.0.0.1:5173",
    )

    # Model / AI gateway credentials, OrcaRouter & OpenRouter (§23)
    llm_api_key: str | None = None
    orcarouter_api_key: str | None = None
    orcarouter_base_url: str = "https://api.orcarouter.ai/v1"
    orcarouter_model: str = "orcarouter/auto"
    openrouter_api_key: str | None = None
    openrouter_base_url: str = "https://openrouter.ai/api/v1"
    openrouter_model: str = "apodex/apodex-1.1-mini:free"

    # Provider-neutral OpenAI-compatible model endpoint, including local Ollama (§23)
    model_api_key: str | None = None
    model_base_url: str = "http://127.0.0.1:11434/v1"
    model_name: str = "llama3.2"
    model_provider_name: str = "openai-compatible"
    model_user_agent: str | None = None
    model_provider_timeout_seconds: float = 5.0
    model_gateway_timeout_seconds: float = 3.0
    model_allow_private_network: bool = False

    # JEV Decision Engine (§23, §28, ADR-0015)
    jev_endpoint_url: str | None = None
    jev_api_key: str | None = None

    # OpenTelemetry / OTLP export (Req 16.1, 16.5, ADR-0014)
    otel_exporter_otlp_endpoint: str | None = None
    otel_max_queue: int = 2048
    otel_sdk_disabled: bool = False

    # Live payments safety flag (§151)
    live_payments_enabled: bool = False

    # Standards-based Token Auth & DPoP (ADR-0010, F-10)
    token_issuers: tuple[str, ...] = ()
    token_audience: str = "agentpay"  # noqa: S105
    token_tenant_claim: str = "tenant_id"  # noqa: S105
    dpop_required: bool = False
    max_agent_token_lifetime_seconds: int = 900
    public_base_url: str = "https://api.agentpay.local"
    api_key_auth_enabled: bool = False
    allow_api_keys_in_production: bool = False

    # Shared state & serving limits (ADR-0011, ADR-0012, F-09, F-14)
    max_inflight_requests: int = 64
    drain_timeout_seconds: float = 25.0
    checkout_claim_ttl_seconds: float = 300.0
    body_read_timeout_seconds: float = 30.0
    approval_ttl_seconds: float = 900.0
    approval_execution_window_seconds: float = 300.0

    @property
    def is_production_like(self) -> bool:
        """Return True if environment is sandbox or production (§11, §151)."""
        return self.environment in (Environment.SANDBOX, Environment.PRODUCTION)

    def __post_init__(self) -> None:
        """Validate invariant contracts fail-closed (§2.4, §151, AP-005)."""
        for field_name, env_name in (
            ("checkout_claim_ttl_seconds", "AGENTPAY_CHECKOUT_CLAIM_TTL_SECONDS"),
            ("approval_ttl_seconds", "AGENTPAY_APPROVAL_TTL_SECONDS"),
            (
                "approval_execution_window_seconds",
                "AGENTPAY_APPROVAL_EXECUTION_WINDOW_SECONDS",
            ),
        ):
            value = getattr(self, field_name)
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                or value <= 0
            ):
                raise ConfigValidationError(f"{env_name} must be a positive finite number")

        # 1. Reject live payments unconditionally in MVP (§151)
        if self.live_payments_enabled or str(self.payment_provider).lower() in (
            "live",
            "razorpay_live",
            "stripe_live",
        ):
            raise LivePaymentDisabledError(
                "Live payments are disabled by default. Autonomous live transactions are "
                "prohibited under current milestone (§151)."
            )

        # CV-4: STRIPE_API_KEY with live key prefix is prohibited
        if self.stripe_api_key:
            sk = self.stripe_api_key.strip()
            if sk.startswith("sk_live_") or sk.startswith("rk_live_"):
                raise LivePaymentDisabledError(
                    "STRIPE_API_KEY with live key prefix is prohibited (§151)"
                )

        # CV-3: Stripe-backed provider in a production-like environment requires valid sk_test_ key
        if (
            self.payment_provider
            in (PaymentProviderType.STRIPE_TEST_MODE, PaymentProviderType.STRIPE)
            and self.is_production_like
        ):
            if is_placeholder_secret(self.stripe_api_key):
                raise ConfigValidationError(
                    f"STRIPE_API_KEY is missing or a placeholder string in "
                    f"'{self.environment.value}' environment."
                )
            sk = self.stripe_api_key.strip() if self.stripe_api_key else ""
            if not sk.startswith("sk_test_"):
                raise ConfigValidationError(
                    f"STRIPE_API_KEY must begin with 'sk_test_', got '{sk[:10]}...'"
                )
            if len(sk) < 16:
                raise ConfigValidationError("STRIPE_API_KEY length must be at least 16 chars")

        # 2. Demo data seeding validation
        if self.seed_demo_data:
            if self.environment == Environment.PRODUCTION:
                raise ConfigValidationError(
                    "Demo data seeding with 2099-expiry credentials is strictly prohibited "
                    "in production environment."
                )
            if (
                self.environment in (Environment.SANDBOX, Environment.DEVELOPMENT)
                and not self.allow_unsafe_demo_seed
            ):
                raise ConfigValidationError(
                    f"Demo data seeding is rejected in '{self.environment.value}' environment "
                    f"unless AGENTPAY_UNSAFE_ALLOW_DEMO_SEED=true is explicitly set."
                )

        # 3. Sandbox credential validation
        if (
            self.payment_provider
            in (PaymentProviderType.RAZORPAY_SANDBOX, PaymentProviderType.RAZORPAY)
            and self.environment == Environment.SANDBOX
        ) or self.payment_provider == PaymentProviderType.RAZORPAY_SANDBOX:
            if is_placeholder_secret(self.razorpay_key_id):
                raise ConfigValidationError(
                    "RAZORPAY_KEY_ID is missing or a placeholder string in sandbox mode."
                )
            if is_placeholder_secret(self.razorpay_key_secret):
                raise ConfigValidationError(
                    "RAZORPAY_KEY_SECRET is missing or a placeholder string in sandbox mode."
                )
            k_id = self.razorpay_key_id.strip() if self.razorpay_key_id else ""
            k_sec = self.razorpay_key_secret.strip() if self.razorpay_key_secret else ""
            if not k_id.startswith("rzp_test_"):
                raise ConfigValidationError(
                    f"RAZORPAY_KEY_ID must begin with 'rzp_test_', got '{k_id[:10]}...'"
                )
            if len(k_id) < 14:
                raise ConfigValidationError("RAZORPAY_KEY_ID length must be at least 14 chars")
            if len(k_sec) < 16:
                raise ConfigValidationError("RAZORPAY_KEY_SECRET length must be at least 16 chars")

        # 4. CORS configuration validation in production (§62, AP-010)
        if self.environment == Environment.PRODUCTION and (
            not self.cors_allowed_origins or "*" in self.cors_allowed_origins
        ):
            raise ConfigValidationError(
                "Wildcard CORS ('*') is prohibited in production mode. Set AGENTPAY_CORS_ALLOWED_ORIGINS to explicit origins (§62, AP-010)."
            )

        # 5. Advisory AI / OrcaRouter credential validation (§23)
        if self.decision_engine == DecisionEngineType.ORCAROUTER and is_placeholder_secret(
            self.orcarouter_api_key
        ):
            raise ConfigValidationError(
                f"ORCAROUTER_API_KEY is missing or a placeholder string when decision_engine is '{self.decision_engine.value}'."
            )

        # 5b. OpenAI-compatible model endpoint validation (§23). A model name is
        #     mandatory; the API key may be omitted for local endpoints (e.g. Ollama).
        if self.decision_engine == DecisionEngineType.OPENAI_COMPATIBLE:
            if not self.model_base_url.strip():
                raise ConfigValidationError(
                    "AGENTPAY_MODEL_BASE_URL is required when decision_engine is 'openai_compatible'."
                )
            if not self.model_name.strip():
                raise ConfigValidationError(
                    "AGENTPAY_MODEL_NAME is required when decision_engine is 'openai_compatible'."
                )
            for field_name, env_name in (
                ("model_provider_timeout_seconds", "AGENTPAY_MODEL_PROVIDER_TIMEOUT_SECONDS"),
                ("model_gateway_timeout_seconds", "AGENTPAY_MODEL_GATEWAY_TIMEOUT_SECONDS"),
            ):
                value = getattr(self, field_name)
                if (
                    isinstance(value, bool)
                    or not isinstance(value, (int, float))
                    or not math.isfinite(value)
                    or value <= 0
                ):
                    raise ConfigValidationError(f"{env_name} must be a positive finite number")
            if self.model_user_agent is not None and (
                not self.model_user_agent.strip()
                or "\r" in self.model_user_agent
                or "\n" in self.model_user_agent
            ):
                raise ConfigValidationError(
                    "AGENTPAY_MODEL_USER_AGENT must be non-empty and cannot contain line breaks"
                )

        # 6. Advisory AI / OpenRouter credential validation (§23)
        if self.decision_engine == DecisionEngineType.OPENROUTER and is_placeholder_secret(
            self.openrouter_api_key
        ):
            raise ConfigValidationError(
                "OPENROUTER_API_KEY is missing or a placeholder string when decision_engine is 'openrouter'."
            )

        # 6a. JEV Decision Engine validation (ADR-0015)
        if self.decision_engine == DecisionEngineType.JEV:
            if not self.jev_endpoint_url or not self.jev_endpoint_url.strip():
                raise ConfigValidationError(
                    "JEV_ENDPOINT_URL is required when decision_engine is 'jev'."
                )
            if self.environment != Environment.LOCAL and not self.jev_endpoint_url.startswith(
                "https://"
            ):
                raise ConfigValidationError(
                    "JEV_ENDPOINT_URL must use HTTPS outside local development."
                )
            if (
                self.jev_api_key
                and is_placeholder_secret(self.jev_api_key)
                and self.is_production_like
            ):
                raise ConfigValidationError(
                    "JEV_API_KEY cannot be a placeholder in sandbox/production."
                )

        # 6b. OTLP max queue validation (Req 16.5)
        if not (1 <= self.otel_max_queue <= 65536):
            raise ConfigValidationError("AGENTPAY_OTEL_MAX_QUEUE must be between 1 and 65536.")

        # 7. Webhook signing secrets must be explicitly configured outside local/dev (§61).
        #    Verifying HMAC signatures against a publicly-known default secret is
        #    equivalent to no verification: anyone can forge provider webhooks.
        if self.is_production_like:
            for _field_name, _label in (
                ("razorpay_webhook_secret", "RAZORPAY_WEBHOOK_SECRET"),
                ("stripe_webhook_secret", "STRIPE_WEBHOOK_SECRET"),
            ):
                if is_placeholder_secret(getattr(self, _field_name)):
                    raise ConfigValidationError(
                        f"{_label} is missing or a placeholder string in "
                        f"'{self.environment.value}' environment. Webhook HMAC "
                        "verification requires an explicitly configured secret (§61)."
                    )

            # CV-5: Webhook secrets must be distinct in production-like environments
            secrets_to_check = [
                ("RAZORPAY_WEBHOOK_SECRET", self.razorpay_webhook_secret),
                ("STRIPE_WEBHOOK_SECRET", self.stripe_webhook_secret),
                ("AGENTPAY_GENERIC_WEBHOOK_SECRET", self.generic_webhook_secret),
            ]
            for i, (name1, s1) in enumerate(secrets_to_check):
                for j, (name2, s2) in enumerate(secrets_to_check):
                    if i < j and s1 and s2 and s1 == s2:
                        raise ConfigValidationError(
                            f"Webhook secrets must be distinct: {name1} and {name2} cannot be identical"
                        )

        # CV-2: AGENTPAY_PAYMENT_PROVIDER cannot be a simulator in production
        if self.environment == Environment.PRODUCTION and self.payment_provider in (
            PaymentProviderType.MOCK,
            PaymentProviderType.IN_MEMORY_RAZORPAY,
            PaymentProviderType.IN_MEMORY_STRIPE,
        ):
            raise ConfigValidationError(
                "AGENTPAY_PAYMENT_PROVIDER cannot be a simulator or mock in production environment"
            )

        # CV-1: DATABASE_URL is required in sandbox and production environments
        if self.is_production_like and not self.database_url:
            raise ConfigValidationError(
                "DATABASE_URL is required in sandbox and production environments"
            )

        # CV-7: x402 signing secret must be >= 32 bytes and non-placeholder in sandbox/production
        if self.is_production_like:
            x402_sec = self.x402_signing_secret.strip() if self.x402_signing_secret else ""
            if (
                is_placeholder_secret(self.x402_signing_secret)
                or len(x402_sec.encode("utf-8")) < 32
            ):
                raise ConfigValidationError(
                    "AGENTPAY_X402_SIGNING_SECRET is missing, a placeholder, or shorter than 32 bytes "
                    f"in '{self.environment.value}' environment (§7.2)."
                )

        # CV-8: API-key authentication in production requires explicit opt-in
        if (
            self.environment == Environment.PRODUCTION
            and self.api_key_auth_enabled
            and not self.allow_api_keys_in_production
        ):
            raise ConfigValidationError(
                "AGENTPAY_ALLOW_API_KEYS_IN_PRODUCTION=true is required when API-key "
                "authentication is enabled in production (§12.9)."
            )

        if self.webhook_dedup_cache_max < 1:
            raise ConfigValidationError("AGENTPAY_WEBHOOK_DEDUP_CACHE_MAX must be >= 1")

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> AppConfig:
        """Parse and validate configuration from environment variables once at startup."""
        e = env if env is not None else os.environ

        # 1. Environment
        raw_env = e.get("AGENTPAY_ENVIRONMENT", "local").strip().lower()
        try:
            environment = Environment(raw_env)
        except ValueError as exc:
            raise ConfigValidationError(
                f"Invalid AGENTPAY_ENVIRONMENT '{raw_env}'. Must be one of: "
                f"{[m.value for m in Environment]}"
            ) from exc

        # 2. Payment Provider
        raw_provider = e.get("AGENTPAY_PAYMENT_PROVIDER", "mock").strip().lower()
        if raw_provider in ("live", "razorpay_live", "stripe_live"):
            raise LivePaymentDisabledError(
                "Live payments are disabled by default. Autonomous live transactions are "
                "prohibited under current milestone (§151)."
            )
        normalized_provider = raw_provider
        if raw_provider == "razorpay":
            if environment == Environment.SANDBOX:
                normalized_provider = "razorpay_sandbox"
            else:
                normalized_provider = "in_memory_razorpay"
        elif raw_provider == "stripe":
            normalized_provider = "stripe_test_mode"

        try:
            payment_provider = PaymentProviderType(normalized_provider)
        except ValueError as exc:
            raise ConfigValidationError(
                f"Invalid AGENTPAY_PAYMENT_PROVIDER '{raw_provider}'. Must be one of: "
                f"{[p.value for p in PaymentProviderType]} or aliases ['razorpay', 'stripe']"
            ) from exc

        # 3. Decision Engine
        raw_decision = e.get("AGENTPAY_DECISION_ENGINE", "mock").strip().lower()
        try:
            decision_engine = DecisionEngineType(raw_decision)
        except ValueError as exc:
            raise ConfigValidationError(
                f"Invalid AGENTPAY_DECISION_ENGINE '{raw_decision}'. Must be one of: "
                f"{[d.value for d in DecisionEngineType]}"
            ) from exc

        # 4. Persistence & Seeding
        db_url = e.get("DATABASE_URL") or e.get("AGENTPAY_DATABASE_URL")
        # Demo seeding is a local-only convenience. Development must opt in
        # explicitly, and doing so still requires the unsafe-demo-seed override
        # below, so a development deployment can never silently create 2099-expiry
        # demo credentials (§151, AP-005).
        default_seed = environment is Environment.LOCAL
        seed_demo = _parse_bool(e.get("AGENTPAY_SEED_DEMO_DATA"), default=default_seed)
        allow_unsafe_seed = _parse_bool(e.get("AGENTPAY_UNSAFE_ALLOW_DEMO_SEED"), default=False)
        tenant_id = e.get("AGENTPAY_TENANT_ID", "tenant_01").strip() or "tenant_01"

        # 5. Credentials
        rzp_key_id = e.get("RAZORPAY_KEY_ID")
        rzp_key_secret = e.get("RAZORPAY_KEY_SECRET")
        rzp_wh_secret = e.get("RAZORPAY_WEBHOOK_SECRET")
        stripe_key = e.get("STRIPE_API_KEY")
        stripe_wh_secret = e.get("STRIPE_WEBHOOK_SECRET")
        generic_wh_secret = e.get("AGENTPAY_GENERIC_WEBHOOK_SECRET") or (
            e.get("AGENTPAY_WEBHOOK_SECRET")
            if environment in (Environment.LOCAL, Environment.DEVELOPMENT)
            else None
        )

        # 6. Observability & AI
        req_obs = _parse_bool(e.get("AGENTPAY_REQUIRE_OBSERVABILITY_AUTH"), default=True)
        log_level = e.get("AGENTPAY_LOG_LEVEL", "INFO").strip().upper()
        raw_proxies = e.get("AGENTPAY_TRUSTED_PROXIES")
        trusted_proxies = (
            tuple(x.strip() for x in raw_proxies.split(",") if x.strip()) if raw_proxies else ()
        )
        x402_signing_secret = e.get("AGENTPAY_X402_SIGNING_SECRET")
        raw_currencies = e.get("AGENTPAY_SUPPORTED_CURRENCIES")
        if raw_currencies:
            supported_currencies = tuple(
                x.strip().upper() for x in raw_currencies.split(",") if x.strip()
            )
        else:
            supported_currencies = ("INR", "USD", "EUR", "GBP")

        raw_x402_assets = e.get("AGENTPAY_X402_ASSET_MAP")
        x402_asset_map: dict[str, str] = {}
        if raw_x402_assets:
            with contextlib.suppress(Exception):
                parsed_assets = json.loads(raw_x402_assets)
                if isinstance(parsed_assets, dict):
                    x402_asset_map = {str(k): str(v) for k, v in parsed_assets.items()}

        raw_ap2_anchors = e.get("AGENTPAY_AP2_TRUST_ANCHORS")
        ap2_trust_anchors: dict[str, tuple[Any, ...]] = {}
        if raw_ap2_anchors and raw_ap2_anchors.strip():
            try:
                parsed_anchors = json.loads(raw_ap2_anchors)
            except ValueError as exc:
                raise ConfigValidationError(
                    "AGENTPAY_AP2_TRUST_ANCHORS must be valid JSON mapping tenant IDs to keys"
                ) from exc
            if not isinstance(parsed_anchors, dict):
                raise ConfigValidationError(
                    "AGENTPAY_AP2_TRUST_ANCHORS must be a JSON object mapping tenant IDs to keys"
                )
            for t_id, t_val in parsed_anchors.items():
                clean_tid = str(t_id).strip()
                if not clean_tid:
                    continue
                if isinstance(t_val, dict) and isinstance(t_val.get("keys"), list):
                    ap2_trust_anchors[clean_tid] = tuple(t_val["keys"])
                elif isinstance(t_val, list):
                    ap2_trust_anchors[clean_tid] = tuple(t_val)
                elif isinstance(t_val, (dict, str)):
                    ap2_trust_anchors[clean_tid] = (t_val,)
                else:
                    raise ConfigValidationError(
                        "AGENTPAY_AP2_TRUST_ANCHORS entries must be a PEM string, JWK dict, JWKS dict, or list"
                    )

        dedup_max_raw = e.get("AGENTPAY_WEBHOOK_DEDUP_CACHE_MAX")
        webhook_dedup_cache_max = 100_000
        if dedup_max_raw and dedup_max_raw.strip():
            try:
                webhook_dedup_cache_max = int(dedup_max_raw)
            except ValueError as err:
                raise ConfigValidationError(
                    "AGENTPAY_WEBHOOK_DEDUP_CACHE_MAX must be an integer"
                ) from err
        raw_cors = e.get("AGENTPAY_CORS_ALLOWED_ORIGINS")
        if raw_cors:
            cors_origins = tuple(x.strip() for x in raw_cors.split(",") if x.strip())
        elif environment == Environment.PRODUCTION:
            cors_origins = ()
        else:
            cors_origins = (
                "http://localhost:3000",
                "http://127.0.0.1:3000",
                "http://localhost:5173",
                "http://127.0.0.1:5173",
            )
        llm_key = e.get("LLM_API_KEY")
        orcarouter_key = e.get("ORCAROUTER_API_KEY") or llm_key
        orcarouter_base = (e.get("ORCAROUTER_BASE_URL") or "https://api.orcarouter.ai/v1").strip()
        orcarouter_model = (e.get("ORCAROUTER_MODEL") or "orcarouter/auto").strip()
        openrouter_key = e.get("OPENROUTER_API_KEY") or llm_key
        openrouter_base = (e.get("OPENROUTER_BASE_URL") or "https://openrouter.ai/api/v1").strip()
        openrouter_model = (e.get("OPENROUTER_MODEL") or "apodex/apodex-1.1-mini:free").strip()
        model_key = e.get("AGENTPAY_MODEL_API_KEY") or llm_key
        model_base = (e.get("AGENTPAY_MODEL_BASE_URL") or "http://127.0.0.1:11434/v1").strip()
        model_name = (e.get("AGENTPAY_MODEL_NAME") or "llama3.2").strip()
        model_provider_name = (e.get("AGENTPAY_MODEL_PROVIDER_NAME") or "openai-compatible").strip()
        model_user_agent = (e.get("AGENTPAY_MODEL_USER_AGENT") or "").strip() or None
        model_provider_timeout = _parse_positive_float(
            e.get("AGENTPAY_MODEL_PROVIDER_TIMEOUT_SECONDS"),
            default=5.0,
            name="AGENTPAY_MODEL_PROVIDER_TIMEOUT_SECONDS",
        )
        model_gateway_timeout = _parse_positive_float(
            e.get("AGENTPAY_MODEL_GATEWAY_TIMEOUT_SECONDS"),
            default=3.0,
            name="AGENTPAY_MODEL_GATEWAY_TIMEOUT_SECONDS",
        )
        model_allow_private = _parse_bool(
            e.get("AGENTPAY_MODEL_ALLOW_PRIVATE_NETWORK"),
            default=False,
        )

        # 7. Live safety flag (§151)
        live_flag = _parse_bool(
            e.get("AGENTPAY_LIVE_PAYMENTS_ENABLED") or e.get("LIVE_PAYMENTS_ENABLED"),
            default=False,
        )

        # 8. Token configuration (ADR-0010)
        token_issuers_raw = e.get("AGENTPAY_TOKEN_ISSUERS")
        if token_issuers_raw:
            token_issuers = tuple(x.strip() for x in token_issuers_raw.split(",") if x.strip())
        else:
            token_issuers = ()
        token_audience = (e.get("AGENTPAY_TOKEN_AUDIENCE") or "agentpay").strip()
        token_tenant_claim = (e.get("AGENTPAY_TOKEN_TENANT_CLAIM") or "tenant_id").strip()
        dpop_required = _parse_bool(e.get("AGENTPAY_DPOP_REQUIRED"), default=False)
        max_agent_lifetime_str = e.get("AGENTPAY_MAX_AGENT_TOKEN_LIFETIME_SECONDS")
        max_agent_lifetime = int(max_agent_lifetime_str) if max_agent_lifetime_str else 900
        public_base_url = (
            e.get("AGENTPAY_PUBLIC_BASE_URL") or "https://api.agentpay.local"
        ).strip()
        api_key_auth_enabled = _parse_bool(e.get("AGENTPAY_API_KEY_AUTH_ENABLED"), default=False)
        allow_api_keys_prod = _parse_bool(
            e.get("AGENTPAY_ALLOW_API_KEYS_IN_PRODUCTION"), default=False
        )

        # 9. Shared state & serving (ADR-0011, ADR-0012)
        max_inflight_str = e.get("AGENTPAY_MAX_INFLIGHT_REQUESTS")
        max_inflight = int(max_inflight_str) if max_inflight_str else 64
        drain_timeout = _parse_positive_float(
            e.get("AGENTPAY_DRAIN_TIMEOUT_SECONDS"),
            default=25.0,
            name="AGENTPAY_DRAIN_TIMEOUT_SECONDS",
        )
        claim_ttl = _parse_positive_float(
            e.get("AGENTPAY_CHECKOUT_CLAIM_TTL_SECONDS"),
            default=300.0,
            name="AGENTPAY_CHECKOUT_CLAIM_TTL_SECONDS",
        )
        body_read_timeout = _parse_positive_float(
            e.get("AGENTPAY_BODY_READ_TIMEOUT_SECONDS"),
            default=30.0,
            name="AGENTPAY_BODY_READ_TIMEOUT_SECONDS",
        )
        approval_ttl = _parse_positive_float(
            e.get("AGENTPAY_APPROVAL_TTL_SECONDS"),
            default=900.0,
            name="AGENTPAY_APPROVAL_TTL_SECONDS",
        )
        approval_execution_window = _parse_positive_float(
            e.get("AGENTPAY_APPROVAL_EXECUTION_WINDOW_SECONDS"),
            default=300.0,
            name="AGENTPAY_APPROVAL_EXECUTION_WINDOW_SECONDS",
        )

        # 10. JEV configuration (ADR-0015)
        jev_endpoint = (e.get("JEV_ENDPOINT_URL") or "").strip() or None
        jev_api_key = e.get("JEV_API_KEY")

        # 11. OTLP export configuration (Req 16.1, 16.5, ADR-0014)
        otel_endpoint = (e.get("OTEL_EXPORTER_OTLP_ENDPOINT") or "").strip() or None
        otel_max_queue_raw = e.get("AGENTPAY_OTEL_MAX_QUEUE") or e.get("OTEL_BSP_MAX_QUEUE_SIZE")
        otel_max_queue = 2048
        if otel_max_queue_raw:
            try:
                otel_max_queue = int(otel_max_queue_raw)
            except ValueError as err:
                raise ConfigValidationError("AGENTPAY_OTEL_MAX_QUEUE must be an integer") from err
        otel_sdk_disabled = _parse_bool(e.get("OTEL_SDK_DISABLED"), default=False)

        return cls(
            environment=environment,
            payment_provider=payment_provider,
            decision_engine=decision_engine,
            database_url=db_url,
            seed_demo_data=seed_demo,
            allow_unsafe_demo_seed=allow_unsafe_seed,
            tenant_id=tenant_id,
            razorpay_key_id=rzp_key_id,
            razorpay_key_secret=rzp_key_secret,
            razorpay_webhook_secret=rzp_wh_secret,
            stripe_api_key=stripe_key,
            stripe_webhook_secret=stripe_wh_secret,
            generic_webhook_secret=generic_wh_secret,
            require_observability_auth=req_obs,
            log_level=log_level,
            trusted_proxies=trusted_proxies,
            x402_signing_secret=x402_signing_secret,
            supported_currencies=supported_currencies,
            x402_asset_map=x402_asset_map,
            ap2_trust_anchors=ap2_trust_anchors,
            webhook_dedup_cache_max=webhook_dedup_cache_max,
            cors_allowed_origins=cors_origins,
            llm_api_key=llm_key,
            orcarouter_api_key=orcarouter_key,
            orcarouter_base_url=orcarouter_base,
            orcarouter_model=orcarouter_model,
            openrouter_api_key=openrouter_key,
            openrouter_base_url=openrouter_base,
            openrouter_model=openrouter_model,
            model_api_key=model_key,
            model_base_url=model_base,
            model_name=model_name,
            model_provider_name=model_provider_name,
            model_user_agent=model_user_agent,
            model_provider_timeout_seconds=model_provider_timeout,
            model_gateway_timeout_seconds=model_gateway_timeout,
            model_allow_private_network=model_allow_private,
            jev_endpoint_url=jev_endpoint,
            jev_api_key=jev_api_key,
            otel_exporter_otlp_endpoint=otel_endpoint,
            otel_max_queue=otel_max_queue,
            otel_sdk_disabled=otel_sdk_disabled,
            live_payments_enabled=live_flag,
            token_issuers=token_issuers,
            token_audience=token_audience,
            token_tenant_claim=token_tenant_claim,
            dpop_required=dpop_required,
            max_agent_token_lifetime_seconds=max_agent_lifetime,
            public_base_url=public_base_url,
            api_key_auth_enabled=api_key_auth_enabled,
            allow_api_keys_in_production=allow_api_keys_prod,
            max_inflight_requests=max_inflight,
            drain_timeout_seconds=drain_timeout,
            checkout_claim_ttl_seconds=claim_ttl,
            body_read_timeout_seconds=body_read_timeout,
            approval_ttl_seconds=approval_ttl,
            approval_execution_window_seconds=approval_execution_window,
        )

    def with_overrides(self, **kwargs: Any) -> AppConfig:
        """Return a new AppConfig with specified field overrides, validating post-init contracts."""
        return replace(self, **kwargs)

    def safe_summary(self) -> dict[str, Any]:
        """Expose safe capability and mode names without leaking secrets (§13, AP-005)."""
        impl_name = PROVIDER_IMPLEMENTATION_NAMES.get(
            self.payment_provider, self.payment_provider.value
        )
        if (
            self.payment_provider == PaymentProviderType.RAZORPAY
            and self.environment == Environment.SANDBOX
        ):
            impl_name = "RazorpaySandboxProvider"

        return {
            "environment": self.environment.value,
            "payment_provider": self.payment_provider.value,
            "payment_provider_implementation": impl_name,
            "decision_engine": self.decision_engine.value,
            "persistence": "relational" if self.database_url else "in_memory",
            "demo_data_seeded": self.seed_demo_data,
            "require_observability_auth": self.require_observability_auth,
            "capabilities": {
                "payments_live": False,
                "razorpay_configured": bool(
                    self.razorpay_key_id and not is_placeholder_secret(self.razorpay_key_id)
                ),
                "stripe_configured": bool(
                    self.stripe_api_key and not is_placeholder_secret(self.stripe_api_key)
                ),
                "model_gateway_enabled": self.decision_engine != DecisionEngineType.MOCK,
                "orcarouter_configured": bool(
                    self.orcarouter_api_key and not is_placeholder_secret(self.orcarouter_api_key)
                ),
                "openrouter_configured": bool(
                    self.openrouter_api_key and not is_placeholder_secret(self.openrouter_api_key)
                ),
                "jev_configured": bool(
                    self.jev_endpoint_url and not is_placeholder_secret(self.jev_endpoint_url)
                ),
                "model_endpoint_configured": bool(self.model_base_url and self.model_name),
            },
        }


__all__ = [
    "AppConfig",
    "ConfigError",
    "ConfigValidationError",
    "DecisionEngineType",
    "Environment",
    "LivePaymentDisabledError",
    "PaymentProviderType",
    "is_placeholder_secret",
]
