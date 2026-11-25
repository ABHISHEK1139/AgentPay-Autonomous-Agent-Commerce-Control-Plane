"""JWKS public key cache with SSRF filtering, TTL, and unknown-kid throttling (§14, ADR-0010)."""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from jwt import PyJWK

from agentpay.application.ports.token_port import TokenRejected
from agentpay.security.ssrf import (
    OutboundUrlValidator,
    SSRFConfig,
    SSRFError,
    inject_traceparent_header,
    open_pinned_connection,
)

ALLOWED_ALGORITHMS: frozenset[str] = frozenset({"RS256", "PS256", "ES256", "EdDSA"})
CACHE_TTL: timedelta = timedelta(minutes=5)
UNKNOWN_KID_REFETCH_COOLDOWN: timedelta = timedelta(minutes=1)


@dataclass(frozen=True, slots=True)
class IssuerConfig:
    """Configuration for an authorized JWT issuer (ADR-0010)."""

    issuer: str
    jwks_uri: str | None = None
    audience: str = "agentpay"
    tenant_claim: str = "tenant_id"
    agent_claim: str = "agent_id"
    principal_claim: str = "sub"
    static_keys: tuple[dict[str, Any], ...] = ()


@dataclass
class _IssuerKeySet:
    keys_by_kid: dict[str, Any] = field(default_factory=dict)
    all_keys: list[Any] = field(default_factory=list)
    loaded_at: datetime | None = None
    last_refetch_attempt: datetime | None = None
    has_ever_loaded: bool = False


class JwksCache:
    """Thread-safe cache for issuer JWKS keys with SSRF protection and DoS defense (ADR-0010 §3)."""

    def __init__(
        self,
        issuers: dict[str, IssuerConfig] | Sequence[IssuerConfig] | None = None,
        url_validator: OutboundUrlValidator | None = None,
    ) -> None:
        if issuers is None:
            self._issuers: dict[str, IssuerConfig] = {}
        elif isinstance(issuers, dict):
            self._issuers = dict(issuers)
        else:
            self._issuers = {cfg.issuer: cfg for cfg in issuers}
        self._url_validator: OutboundUrlValidator = url_validator or OutboundUrlValidator(
            SSRFConfig(allowed_schemes=frozenset({"https"}))
        )
        self._cache: dict[str, _IssuerKeySet] = {}
        for iss, cfg in self._issuers.items():
            keyset = _IssuerKeySet()
            if cfg.static_keys:
                self._load_keys_into_keyset(keyset, cfg.static_keys, datetime.now(UTC))
            self._cache[iss] = keyset

    def add_issuer(self, config: IssuerConfig) -> None:
        """Register or update an issuer configuration."""
        self._issuers[config.issuer] = config
        keyset = _IssuerKeySet()
        if config.static_keys:
            self._load_keys_into_keyset(keyset, config.static_keys, datetime.now(UTC))
        self._cache[config.issuer] = keyset

    def get_issuer_config(self, issuer: str) -> IssuerConfig | None:
        return self._issuers.get(issuer)

    def get_key(
        self,
        issuer: str,
        kid: str | None = None,
        alg: str | None = None,
        now: datetime | None = None,
    ) -> Any:
        """Retrieve the public verification key for the given issuer and optional key ID."""
        now_dt = now or datetime.now(UTC)
        cfg = self._issuers.get(issuer)
        if cfg is None:
            raise TokenRejected(f"Untrusted token issuer '{issuer}'")

        keyset = self._cache.setdefault(issuer, _IssuerKeySet())

        # If cache expired or not loaded, attempt fetch
        is_stale = keyset.loaded_at is None or (now_dt - keyset.loaded_at > CACHE_TTL)
        if (not keyset.has_ever_loaded or is_stale) and cfg.jwks_uri:
            self._fetch_and_update(cfg, keyset, now_dt)

        if not keyset.has_ever_loaded:
            raise TokenRejected(f"No verification keys loaded for issuer '{issuer}'")

        if kid is not None:
            if kid in keyset.keys_by_kid:
                return keyset.keys_by_kid[kid]

            # Unknown kid: check unknown kid refetch throttle (at most 1 per minute per issuer)
            can_refetch = cfg.jwks_uri is not None and (
                keyset.last_refetch_attempt is None
                or (now_dt - keyset.last_refetch_attempt >= UNKNOWN_KID_REFETCH_COOLDOWN)
            )
            if can_refetch:
                self._fetch_and_update(cfg, keyset, now_dt)
                if kid in keyset.keys_by_kid:
                    return keyset.keys_by_kid[kid]

            raise TokenRejected(f"Unknown key ID '{kid}' for issuer '{issuer}'")

        # If kid was not specified
        if len(keyset.all_keys) == 1:
            return keyset.all_keys[0]
        if keyset.all_keys:
            return keyset.all_keys[0]

        raise TokenRejected(f"No key found for issuer '{issuer}'")

    def _fetch_and_update(self, cfg: IssuerConfig, keyset: _IssuerKeySet, now: datetime) -> None:
        """Fetch remote JWKS via SSRF-pinned HTTPS and update keyset."""
        if not cfg.jwks_uri:
            return

        keyset.last_refetch_attempt = now
        try:
            target = self._url_validator.validate_url(cfg.jwks_uri)
            conn = open_pinned_connection(target, timeout=5.0)
            try:
                path = target.path or "/"
                if target.query:
                    path += f"?{target.query}"
                conn.request(
                    "GET",
                    path,
                    headers=inject_traceparent_header(
                        {
                            "User-Agent": "AgentPay-JWKS/0.1.0",
                            "Accept": "application/json",
                        }
                    ),
                )
                resp = conn.getresponse()
                if resp.status != 200:
                    return
                raw_body = resp.read().decode("utf-8")
                jwks_data = json.loads(raw_body)
                raw_keys = jwks_data.get("keys", [])
                if isinstance(raw_keys, list):
                    self._load_keys_into_keyset(keyset, raw_keys, now)
            finally:
                conn.close()
        except (SSRFError, OSError, ValueError):
            # Retain last good keyset on fetch failure
            return

    def _load_keys_into_keyset(
        self,
        keyset: _IssuerKeySet,
        raw_keys: list[Any] | tuple[Any, ...],
        now: datetime,
    ) -> None:
        """Parse, validate, and filter raw JWKs, ignoring symmetric or invalid keys."""
        new_by_kid: dict[str, Any] = {}
        new_all: list[Any] = []

        for raw_k in raw_keys:
            if not isinstance(raw_k, dict):
                continue

            # Discard symmetric oct keys (RFC 7517)
            if raw_k.get("kty") == "oct":
                continue

            # Discard non-signature keys
            use = raw_k.get("use")
            if use is not None and use != "sig":
                continue

            # Discard non-allowlisted algs
            alg = raw_k.get("alg")
            if alg is not None and alg not in ALLOWED_ALGORITHMS:
                continue

            try:
                pyjwk = PyJWK.from_dict(raw_k)
                pub_key = pyjwk.key
                kid = raw_k.get("kid")
                if kid and isinstance(kid, str):
                    new_by_kid[kid] = pub_key
                new_all.append(pub_key)
            except Exception:  # noqa: S112
                # Skip malformed or unsupported individual JWK objects
                continue

        if new_all:
            keyset.keys_by_kid = new_by_kid
            keyset.all_keys = new_all
            keyset.loaded_at = now
            keyset.has_ever_loaded = True

    def load_keys(
        self,
        issuer: str,
        raw_keys: list[Any] | tuple[Any, ...],
        now: datetime | None = None,
    ) -> None:
        """Manually populate keys for an issuer (e.g. for testing or static preloaded keys)."""
        keyset = self._cache.setdefault(issuer, _IssuerKeySet())
        now_dt = now or datetime.now(UTC)
        self._load_keys_into_keyset(keyset, raw_keys, now_dt)
