"""Readiness service implementation (§14, F-14, Requirements 14.2, 14.3)."""

from __future__ import annotations

import concurrent.futures
import logging
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from sqlalchemy import text

from agentpay.application.ports.readiness_port import (
    CheckResult,
    ReadinessChecker,
    ReadinessReport,
)
from agentpay.config.config import AppConfig, PaymentProviderType

logger = logging.getLogger("agentpay.readiness")


def _get_alembic_head() -> str | None:
    """Retrieve current Alembic head revision from script directory."""
    try:
        from alembic.config import Config
        from alembic.script import ScriptDirectory

        ini_candidates = [
            Path("alembic.ini").resolve(),
            Path("infrastructure/database/alembic.ini").resolve(),
            Path(__file__).resolve().parents[6] / "alembic.ini",
        ]
        ini_path = next((p for p in ini_candidates if p.exists()), None)
        if ini_path is None:
            return None
        cfg = Config(str(ini_path))
        script = ScriptDirectory.from_config(cfg)
        heads = script.get_heads()
        return heads[0] if heads else None
    except Exception:
        return None


class ReadinessService(ReadinessChecker):
    """Evaluates readiness of database, migrations, shared state, and payment provider."""

    def __init__(
        self,
        *,
        session_factory: Any | None = None,
        rate_limiter: Any | None = None,
        payment_provider: Any | None = None,
        config: AppConfig | None = None,
        custom_checks: Mapping[str, Callable[[], bool | tuple[bool, str | None]]] | None = None,
        check_timeout_seconds: float = 2.0,
    ) -> None:
        self._session_factory = session_factory
        self._rate_limiter = rate_limiter
        self._payment_provider = payment_provider
        self._config = config
        self._custom_checks = custom_checks
        self._check_timeout = check_timeout_seconds
        self._executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=4, thread_name_prefix="agentpay-readiness"
        )

    def _run_with_timeout(self, fn: Callable[[], CheckResult], check_name: str) -> CheckResult:
        """Run a single check with strict timeout and sanitization."""
        future = self._executor.submit(fn)
        try:
            return future.result(timeout=self._check_timeout)
        except concurrent.futures.TimeoutError:
            return CheckResult(
                name=check_name,
                healthy=False,
                error_message=f"{check_name} check timed out after {self._check_timeout}s",
            )
        except Exception:
            # Strictly sanitize exception details to never leak credentials or urls
            return CheckResult(
                name=check_name,
                healthy=False,
                error_message=f"{check_name} check failed",
            )

    def _check_database(self) -> CheckResult:
        if self._session_factory is None:
            if self._config is not None and self._config.is_production_like:
                return CheckResult(
                    name="database",
                    healthy=False,
                    error_message="No database session factory configured in production",
                )
            return CheckResult(name="database", healthy=True)

        try:
            with self._session_factory() as session:
                session.execute(text("SELECT 1"))
            return CheckResult(name="database", healthy=True)
        except Exception:
            return CheckResult(
                name="database",
                healthy=False,
                error_message="Database connectivity check failed",
            )

    def _check_migrations(self) -> CheckResult:
        if self._session_factory is None:
            if self._config is not None and self._config.is_production_like:
                return CheckResult(
                    name="migrations",
                    healthy=False,
                    error_message="No database configured in production",
                )
            return CheckResult(name="migrations", healthy=True)

        head = _get_alembic_head()
        if head is None:
            return CheckResult(
                name="migrations",
                healthy=False,
                error_message="Could not determine migration head revision",
            )

        try:
            with self._session_factory() as session:
                res = session.execute(text("SELECT version_num FROM alembic_version"))
                row = res.first()
                current_rev = row[0] if row else None
                if current_rev == head:
                    return CheckResult(name="migrations", healthy=True)
                return CheckResult(
                    name="migrations",
                    healthy=False,
                    error_message="Database revision does not equal migration head",
                )
        except Exception:
            return CheckResult(
                name="migrations",
                healthy=False,
                error_message="Failed to query database migration version",
            )

    def _check_shared_state(self) -> CheckResult:
        if self._rate_limiter is None:
            if self._config is not None and self._config.is_production_like:
                return CheckResult(
                    name="shared_state",
                    healthy=False,
                    error_message="No shared state rate limiter configured in production",
                )
            return CheckResult(name="shared_state", healthy=True)

        # If it's SqlAlchemyRateLimiter, probe bucket reachability
        factory = getattr(self._rate_limiter, "session_factory", None) or getattr(
            self._rate_limiter, "_session_factory", None
        )
        if factory is not None:
            try:
                with factory() as session:
                    session.execute(text("SELECT 1 FROM rate_limit_buckets LIMIT 1"))
                return CheckResult(name="shared_state", healthy=True)
            except Exception:
                return CheckResult(
                    name="shared_state",
                    healthy=False,
                    error_message="Shared state rate limit table unreachable",
                )

        # In-memory limiter
        if self._config is not None and self._config.is_production_like:
            return CheckResult(
                name="shared_state",
                healthy=False,
                error_message="In-memory rate limiter forbidden in production",
            )
        return CheckResult(name="shared_state", healthy=True)

    def _check_payment_provider(self) -> CheckResult:
        # Validates configuration only. NO NETWORK CALLS (§14.2)
        if self._config is None:
            return CheckResult(name="payment_provider", healthy=True)

        provider_type = self._config.payment_provider
        is_prod = self._config.is_production_like
        env_value = self._config.environment.value

        if provider_type in (
            PaymentProviderType.MOCK,
            PaymentProviderType.IN_MEMORY_RAZORPAY,
            PaymentProviderType.IN_MEMORY_STRIPE,
        ):
            if env_value == "production" or (is_prod and provider_type == PaymentProviderType.MOCK):
                return CheckResult(
                    name="payment_provider",
                    healthy=False,
                    error_message=f"Simulator payment provider '{provider_type.value}' forbidden in {env_value}",
                )
            return CheckResult(name="payment_provider", healthy=True)

        if provider_type in (
            PaymentProviderType.RAZORPAY,
            PaymentProviderType.RAZORPAY_SANDBOX,
        ):
            key_id = self._config.razorpay_key_id
            secret = self._config.razorpay_key_secret
            if not key_id or not secret:
                return CheckResult(
                    name="payment_provider",
                    healthy=False,
                    error_message="Missing Razorpay key credentials",
                )
            if is_prod and ("placeholder" in key_id.lower() or "placeholder" in secret.lower()):
                return CheckResult(
                    name="payment_provider",
                    healthy=False,
                    error_message="Placeholder Razorpay credentials used in production",
                )
            return CheckResult(name="payment_provider", healthy=True)

        if provider_type in (
            PaymentProviderType.STRIPE,
            PaymentProviderType.STRIPE_TEST_MODE,
        ):
            api_key = self._config.stripe_api_key
            if not api_key:
                return CheckResult(
                    name="payment_provider",
                    healthy=False,
                    error_message="Missing Stripe API key",
                )
            if api_key.strip().startswith(("sk_live_", "rk_live_")):
                return CheckResult(
                    name="payment_provider",
                    healthy=False,
                    error_message="Live Stripe API key forbidden",
                )
            if is_prod and (
                "placeholder" in api_key.lower() or not api_key.strip().startswith("sk_test_")
            ):
                return CheckResult(
                    name="payment_provider",
                    healthy=False,
                    error_message="Invalid or placeholder Stripe API key used in production",
                )
            return CheckResult(name="payment_provider", healthy=True)

    def check_readiness(self) -> ReadinessReport:
        """Run readiness checks and compile report."""
        checks: dict[str, str] = {}
        failed_checks: list[str] = []

        if self._custom_checks is not None:
            for name, fn in self._custom_checks.items():

                def _probe(func: Callable[[], Any] = fn, check_name: str = name) -> CheckResult:
                    res = func()
                    if isinstance(res, tuple):
                        return CheckResult(name=check_name, healthy=res[0], error_message=res[1])
                    return CheckResult(name=check_name, healthy=bool(res))

                result = self._run_with_timeout(_probe, name)
                if result.healthy:
                    checks[name] = "OK"
                else:
                    checks[name] = "FAIL"
                    failed_checks.append(name)
            return ReadinessReport(
                ready=len(failed_checks) == 0,
                checks=checks,
                failed_checks=failed_checks,
            )

        # Standard 4 checks
        probes: list[tuple[str, Callable[[], CheckResult]]] = [
            ("database", self._check_database),
            ("migrations", self._check_migrations),
            ("shared_state", self._check_shared_state),
            ("payment_provider", self._check_payment_provider),
        ]

        for probe_name, probe_fn in probes:
            result = self._run_with_timeout(probe_fn, probe_name)
            if result.healthy:
                checks[probe_name] = "OK"
            else:
                checks[probe_name] = "FAIL"
                failed_checks.append(probe_name)

        return ReadinessReport(
            ready=len(failed_checks) == 0,
            checks=checks,
            failed_checks=failed_checks,
        )


__all__ = ["ReadinessService"]
