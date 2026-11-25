"""JWT token validator enforcing asymmetric algorithm allowlist, claims, lifetime, and DPoP (§14, ADR-0010)."""

from __future__ import annotations

from datetime import UTC, datetime

import jwt

from agentpay.application.ports.token_port import (
    TokenRejected,
    TokenValidator,
    ValidatedPrincipal,
)
from agentpay.security.tokens.dpop import DpopValidator
from agentpay.security.tokens.jwks_cache import ALLOWED_ALGORITHMS, JwksCache

CLOCK_LEEWAY_SECONDS: float = 30.0


class JwtTokenValidator(TokenValidator):
    """Production JWT token validator enforcing cryptographic invariants (RFC 9068, RFC 8725, ADR-0010)."""

    def __init__(
        self,
        jwks_cache: JwksCache,
        dpop_validator: DpopValidator | None = None,
        environment: str = "local",
        default_audience: str = "agentpay",
        max_agent_token_lifetime_seconds: int = 900,
        dpop_required: bool = False,
    ) -> None:
        self.jwks_cache = jwks_cache
        self.dpop_validator = dpop_validator or DpopValidator()
        self.environment = environment.lower()
        self.default_audience = default_audience
        self.max_agent_token_lifetime_seconds = max_agent_token_lifetime_seconds
        self.dpop_required = dpop_required

    def validate(
        self,
        token: str,
        *,
        method: str = "",
        url: str = "",
        dpop_proof: str | None = None,
        now: datetime | None = None,
    ) -> ValidatedPrincipal:
        """Validate token and optional DPoP proof against issuer JWKS and policy constraints."""
        if not token or not isinstance(token, str):
            raise TokenRejected("Missing authentication token")

        try:
            unverified_header = jwt.get_unverified_header(token)
        except Exception as err:
            raise TokenRejected("Malformed token header") from err

        typ = unverified_header.get("typ")
        if typ == "dpop+jwt":
            raise TokenRejected("DPoP proof cannot be used as an access token")

        alg = unverified_header.get("alg")
        if not alg or alg not in ALLOWED_ALGORITHMS:
            raise TokenRejected(f"Disallowed token algorithm '{alg}'")

        kid = unverified_header.get("kid")

        try:
            unverified_claims = jwt.decode(
                token,
                options={
                    "verify_signature": False,
                    "verify_exp": False,
                    "verify_nbf": False,
                    "verify_aud": False,
                    "verify_iss": False,
                },
            )
        except Exception as err:
            raise TokenRejected("Malformed token payload") from err

        issuer = unverified_claims.get("iss")
        if not issuer or not isinstance(issuer, str):
            raise TokenRejected("Missing or invalid 'iss' claim in token")

        cfg = self.jwks_cache.get_issuer_config(issuer)
        if cfg is None:
            raise TokenRejected(f"Untrusted token issuer '{issuer}'")

        now_dt = now or datetime.now(UTC)
        verification_key = self.jwks_cache.get_key(issuer, kid=kid, alg=alg, now=now_dt)

        expected_audience = cfg.audience or self.default_audience

        try:
            payload = jwt.decode(
                token,
                verification_key,
                algorithms=[alg],
                audience=expected_audience,
                issuer=issuer,
                options={
                    "require": ["exp", "iss", "aud"],
                    "verify_signature": True,
                    "verify_exp": False,  # Manual check with clock leeway and custom 'now'
                    "verify_nbf": False,  # Manual check with clock leeway and custom 'now'
                    "verify_aud": True,
                    "verify_iss": True,
                },
            )
        except jwt.exceptions.InvalidAudienceError as err:
            raise TokenRejected(f"Token audience mismatch: {err}") from err
        except jwt.exceptions.InvalidIssuerError as err:
            raise TokenRejected(f"Token issuer mismatch: {err}") from err
        except jwt.exceptions.PyJWTError as err:
            raise TokenRejected(f"Invalid token signature: {err}") from err

        # Verify exp and nbf with custom now and 30s leeway
        now_ts = now_dt.timestamp()
        exp = payload.get("exp")
        if not isinstance(exp, (int, float)):
            raise TokenRejected("Missing or non-numeric 'exp' claim in token")

        if exp <= (now_ts - CLOCK_LEEWAY_SECONDS):
            raise TokenRejected("Token has expired")

        nbf = payload.get("nbf")
        if nbf is not None:
            if not isinstance(nbf, (int, float)):
                raise TokenRejected("Non-numeric 'nbf' claim in token")
            if nbf > (now_ts + CLOCK_LEEWAY_SECONDS):
                raise TokenRejected("Token is not yet valid (nbf)")

        # In production, enforce maximum agent token lifetime bound (Req 12.6)
        if self.environment == "production":
            lifetime = exp - now_ts
            if lifetime > self.max_agent_token_lifetime_seconds:
                raise TokenRejected(
                    f"Agent token lifetime {int(lifetime)}s exceeds production maximum {self.max_agent_token_lifetime_seconds}s"
                )

        # Extract tenant claim
        tenant_claim_name = cfg.tenant_claim or "tenant_id"
        tenant_id = payload.get(tenant_claim_name)
        if not tenant_id or not isinstance(tenant_id, str):
            raise TokenRejected(f"Missing or invalid tenant claim '{tenant_claim_name}' in token")

        # Extract agent_id and principal_id
        agent_claim_name = cfg.agent_claim or "agent_id"
        agent_id = payload.get(agent_claim_name)
        if agent_id is not None and not isinstance(agent_id, str):
            agent_id = str(agent_id)

        principal_claim_name = cfg.principal_claim or "sub"
        principal_id = payload.get(principal_claim_name) or payload.get("sub")
        if not principal_id or not isinstance(principal_id, str):
            principal_id = str(payload.get("user_id") or "")

        subject = str(payload.get("sub", ""))

        # Scopes extraction
        scopes_raw = payload.get("scope") or payload.get("scopes") or payload.get("scp") or ()
        if isinstance(scopes_raw, str):
            scopes = frozenset(scopes_raw.split())
        elif isinstance(scopes_raw, (list, tuple, set, frozenset)):
            scopes = frozenset(str(s) for s in scopes_raw)
        else:
            scopes = frozenset()

        # DPoP confirmation binding check (RFC 9449)
        cnf = payload.get("cnf")
        confirmation_jkt: str | None = None
        if isinstance(cnf, dict):
            confirmation_jkt = cnf.get("jkt")

        if confirmation_jkt or self.dpop_required:
            if not dpop_proof:
                raise TokenRejected("DPoP proof required for DPoP-bound token")
            self.dpop_validator.validate_proof(
                dpop_proof,
                access_token=token,
                method=method,
                url=url,
                expected_jkt=confirmation_jkt,
                tenant_id=tenant_id,
                now=now_dt,
            )

        exp_dt = datetime.fromtimestamp(exp, tz=UTC)

        return ValidatedPrincipal(
            issuer=issuer,
            subject=subject,
            tenant_id=tenant_id,
            agent_id=agent_id,
            principal_id=principal_id,
            scopes=scopes,
            expires_at=exp_dt,
            confirmation_jkt=confirmation_jkt,
            claims=payload,
        )

    def validate_token(
        self,
        token: str,
        dpop_proof: str | None = None,
        method: str = "",
        url: str = "",
        now: datetime | None = None,
    ) -> ValidatedPrincipal:
        """Alias for validate with flexible signature."""
        return self.validate(
            token,
            method=method,
            url=url,
            dpop_proof=dpop_proof,
            now=now,
        )
