"""RFC 9449 OAuth 2.0 Demonstrating Proof of Possession (DPoP) validator (§14, ADR-0010 §4)."""

from __future__ import annotations

import base64
import hashlib
import json
import threading
from datetime import UTC, datetime
from typing import Any, Protocol
from urllib.parse import urlparse

import jwt
from jwt import PyJWK

from agentpay.application.ports.token_port import TokenRejected
from agentpay.infrastructure.database.models.dpop import DpopProofJtiModel

ALLOWED_DPOP_ALGORITHMS: frozenset[str] = frozenset({"RS256", "PS256", "ES256", "EdDSA"})
FORBIDDEN_JWK_MEMBERS: frozenset[str] = frozenset({"d", "p", "q", "dp", "dq", "qi", "k"})


def compute_jwk_thumbprint(jwk: dict[str, Any]) -> str:
    """Compute the RFC 7638 SHA-256 thumbprint of a JWK."""
    kty = jwk.get("kty")
    if kty == "RSA":
        members = {"e": jwk["e"], "kty": "RSA", "n": jwk["n"]}
    elif kty == "EC":
        members = {
            "crv": jwk["crv"],
            "kty": "EC",
            "x": jwk["x"],
            "y": jwk["y"],
        }
    elif kty == "OKP":
        members = {"crv": jwk["crv"], "kty": "OKP", "x": jwk["x"]}
    else:
        raise TokenRejected(f"Unsupported JWK kty '{kty}' for thumbprint")

    canonical_json = json.dumps(members, separators=(",", ":"), sort_keys=True).encode("utf-8")
    digest = hashlib.sha256(canonical_json).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def compute_ath(access_token: str) -> str:
    """Compute the RFC 9449 §4.2 access token hash (ath)."""
    digest = hashlib.sha256(access_token.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def normalize_dpop_url(url: str, public_base_url: str = "") -> str:
    """Normalize request URL for DPoP htu comparison (RFC 9449 §4.2)."""
    parsed = urlparse(url)
    scheme = parsed.scheme.lower() if parsed.scheme else ""
    netloc = parsed.netloc.lower() if parsed.netloc else ""
    path = parsed.path or "/"

    if not scheme and public_base_url:
        base_parsed = urlparse(public_base_url)
        scheme = base_parsed.scheme.lower()
        netloc = base_parsed.netloc.lower()

    if scheme and netloc:
        return f"{scheme}://{netloc}{path}"
    return path


class DpopReplayRepository(Protocol):
    """Port for single-use DPoP proof replay protection."""

    def record_jti(self, tenant_id: str, jti_hash: str, expires_at: datetime) -> bool:
        """Atomically record a proof's jti. Return False if already recorded."""
        ...


class InMemoryDpopReplayRepository:
    """In-memory thread-safe DPoP replay cache for local and test execution."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._jtis: dict[tuple[str, str], datetime] = {}

    def record_jti(self, tenant_id: str, jti_hash: str, expires_at: datetime) -> bool:
        key = (tenant_id, jti_hash)
        now = datetime.now(UTC)
        with self._lock:
            # Lazy cleanup of expired items
            expired = [k for k, exp in self._jtis.items() if exp < now]
            for k in expired:
                del self._jtis[k]

            if key in self._jtis:
                return False
            self._jtis[key] = expires_at
            return True


class SqlAlchemyDpopReplayRepository:
    """Shared PostgreSQL/SQLite DPoP replay store using table dpop_proof_jtis."""

    def __init__(self, session_factory: Any) -> None:
        self._session_factory = session_factory

    def record_jti(self, tenant_id: str, jti_hash: str, expires_at: datetime) -> bool:
        from sqlalchemy.exc import IntegrityError, OperationalError, SQLAlchemyError

        from agentpay.domain.errors import DependencyUnavailableError

        try:
            with self._session_factory() as session:
                model = DpopProofJtiModel(
                    tenant_id=tenant_id,
                    jti_hash=jti_hash,
                    expires_at=expires_at,
                )
                session.add(model)
                try:
                    session.commit()
                    return True
                except IntegrityError:
                    session.rollback()
                    return False
                except (OperationalError, SQLAlchemyError) as exc:
                    session.rollback()
                    raise DependencyUnavailableError(
                        "DPoP replay store is currently unavailable"
                    ) from exc
        except OperationalError as exc:
            raise DependencyUnavailableError("DPoP replay store is currently unavailable") from exc


class DpopValidator:
    """RFC 9449 DPoP proof verification and replay prevention."""

    def __init__(
        self,
        replay_repo: DpopReplayRepository | None = None,
        public_base_url: str = "https://api.agentpay.local",
    ) -> None:
        self.replay_repo = replay_repo or InMemoryDpopReplayRepository()
        self.public_base_url = public_base_url

    def validate_proof(
        self,
        proof: str,
        *,
        access_token: str,
        method: str,
        url: str,
        expected_jkt: str | None = None,
        tenant_id: str = "",
        now: datetime | None = None,
    ) -> str:
        """Validate DPoP proof JWT and return verified JWK thumbprint."""
        if not proof or not isinstance(proof, str):
            raise TokenRejected("Missing DPoP proof")

        try:
            unverified_header = jwt.get_unverified_header(proof)
        except Exception as err:
            raise TokenRejected("Malformed DPoP proof header") from err

        typ = unverified_header.get("typ")
        if typ != "dpop+jwt":
            raise TokenRejected(f"Invalid DPoP proof typ '{typ}'; expected 'dpop+jwt'")

        alg = unverified_header.get("alg")
        if alg not in ALLOWED_DPOP_ALGORITHMS:
            raise TokenRejected(f"Disallowed DPoP proof algorithm '{alg}'")

        jwk = unverified_header.get("jwk")
        if not isinstance(jwk, dict):
            raise TokenRejected("DPoP proof header missing embedded jwk")

        # Disallow private key components in embedded JWK
        if any(secret_param in jwk for secret_param in FORBIDDEN_JWK_MEMBERS):
            raise TokenRejected("DPoP embedded jwk contains private key components")

        thumbprint = compute_jwk_thumbprint(jwk)
        if expected_jkt is not None and thumbprint != expected_jkt:
            raise TokenRejected(
                f"DPoP thumbprint '{thumbprint}' does not match token confirmation '{expected_jkt}'"
            )

        try:
            pyjwk = PyJWK.from_dict(jwk)
            pub_key = pyjwk.key
        except Exception as err:
            raise TokenRejected("Cannot parse embedded DPoP jwk") from err

        try:
            payload = jwt.decode(
                proof,
                pub_key,
                algorithms=[alg],
                options={"verify_signature": True, "verify_exp": False},
            )
        except Exception as err:
            raise TokenRejected(f"DPoP proof signature invalid: {err}") from err

        # Verify htm
        htm = payload.get("htm")
        if not htm or not isinstance(htm, str) or htm.upper() != method.upper():
            raise TokenRejected(f"DPoP proof htm '{htm}' does not match request method '{method}'")

        # Verify htu
        htu = payload.get("htu")
        if not htu or not isinstance(htu, str):
            raise TokenRejected("DPoP proof missing htu claim")

        normalized_expected_url = normalize_dpop_url(url, self.public_base_url)
        normalized_proof_url = normalize_dpop_url(htu, self.public_base_url)
        if normalized_proof_url != normalized_expected_url:
            raise TokenRejected(
                f"DPoP proof htu '{normalized_proof_url}' does not match request '{normalized_expected_url}'"
            )

        # Verify ath
        ath = payload.get("ath")
        expected_ath = compute_ath(access_token)
        if ath != expected_ath:
            raise TokenRejected("DPoP proof ath claim does not match access token hash")

        # Verify iat (±60 seconds leeway)
        iat = payload.get("iat")
        if not isinstance(iat, (int, float)):
            raise TokenRejected("DPoP proof missing or invalid iat claim")

        now_dt = now or datetime.now(UTC)
        now_ts = now_dt.timestamp()
        if abs(now_ts - iat) > 60:
            raise TokenRejected(f"DPoP proof iat clock skew exceeds 60s (iat={iat}, now={now_ts})")

        # Verify jti single-use replay
        jti = payload.get("jti")
        if not jti or not isinstance(jti, str):
            raise TokenRejected("DPoP proof missing jti claim")

        jti_hash = hashlib.sha256(jti.encode("utf-8")).hexdigest()
        expires_at = datetime.fromtimestamp(iat + 120, tz=UTC)
        recorded = self.replay_repo.record_jti(tenant_id, jti_hash, expires_at)
        if not recorded:
            raise TokenRejected("DPoP proof jti has already been used (replay detected)")

        return thumbprint
