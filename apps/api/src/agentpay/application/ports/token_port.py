"""Token validation port and principal data structures (§14, ADR-0010)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

from agentpay.domain.errors import DomainError


@dataclass(frozen=True, slots=True)
class ValidatedPrincipal:
    """Immutable representation of a cryptographic token's validated claims (ADR-0010)."""

    issuer: str
    subject: str
    tenant_id: str
    agent_id: str | None
    principal_id: str
    scopes: frozenset[str]
    expires_at: datetime
    confirmation_jkt: str | None = None
    claims: dict[str, Any] = field(default_factory=dict)


class TokenRejected(DomainError):  # noqa: N818
    """Raised when authentication token validation fails (RFC 6750, ADR-0010)."""

    code: str = "UNAUTHENTICATED"
    http_status: int = 401

    def __init__(
        self,
        message: str = "Invalid authentication credentials",
        code: str = "UNAUTHENTICATED",
    ) -> None:
        super().__init__(message)
        self.code = code


class TokenValidator(Protocol):
    """Port for validating authentication tokens and sender constraints (ADR-0010)."""

    def validate(
        self,
        token: str,
        *,
        method: str = "",
        url: str = "",
        dpop_proof: str | None = None,
        now: datetime | None = None,
    ) -> ValidatedPrincipal:
        """Validate an access token and optional DPoP proof against issuer trust roots."""
        ...

    def validate_token(
        self,
        token: str,
        dpop_proof: str | None = None,
        method: str = "",
        url: str = "",
        now: datetime | None = None,
    ) -> ValidatedPrincipal:
        """Alias for validate with flexible argument order."""
        ...
