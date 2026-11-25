"""Environment-backed and File-mount SecretProvider implementations (§58, Req 20.3)."""

from __future__ import annotations

import os
from datetime import UTC, datetime

from agentpay.application.ports.secret_port import RotatingSecret, SecretProvider
from agentpay.security.secrets.file_mount import FileMountSecretProvider

__all__ = ["EnvSecretProvider", "FileMountSecretProvider"]


class EnvSecretProvider(SecretProvider):
    """Retrieves secrets and rotating secrets from process environment variables."""

    def get(self, name: str) -> str | None:
        val = os.environ.get(name)
        return val.strip() if val else None

    def get_rotating(self, name: str) -> RotatingSecret | None:
        current = self.get(name)
        if not current:
            return None

        previous = self.get(f"{name}_PREVIOUS")
        prev_until_str = self.get(f"{name}_PREVIOUS_VALID_UNTIL")
        prev_until_dt: datetime | None = None

        if prev_until_str:
            try:
                prev_until_dt = datetime.fromisoformat(
                    prev_until_str.replace("Z", "+00:00")
                ).astimezone(UTC)
            except ValueError:
                prev_until_dt = None

        return RotatingSecret(
            current=current,
            previous=previous,
            previous_valid_until=prev_until_dt,
        )
