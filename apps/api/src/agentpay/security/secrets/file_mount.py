"""File-mount SecretProvider implementation (§58, Req 20.3).

Loads configuration secrets and rotating cryptographic keys from a secured filesystem mount
(e.g., Kubernetes Secrets or Docker Compose secrets at /run/secrets/).
Enforces strict POSIX permissions (0400 or 0600) on non-Windows platforms,
and caches contents with a stat-based TTL.
"""

from __future__ import annotations

import os
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

from agentpay.application.ports.secret_port import RotatingSecret, SecretProvider


class FileMountSecretProvider(SecretProvider):
    """Retrieves secrets from file mounts with permission enforcement and stat TTL caching."""

    def __init__(
        self,
        secrets_dir: str | Path = "/run/secrets",
        ttl_seconds: float = 30.0,
        enforce_permissions: bool = True,
    ) -> None:
        self.secrets_dir = Path(secrets_dir).resolve()
        self.ttl_seconds = max(0.0, float(ttl_seconds))
        self.enforce_permissions = enforce_permissions
        self._lock = threading.Lock()
        # Cache entry: key -> (value, loaded_at_monotonic, mtime, size)
        self._cache: dict[str, tuple[str, float, float, int]] = {}

    def get(self, name: str) -> str | None:
        """Read a secret value by file name within secrets_dir."""
        clean_name = name.strip()
        if not clean_name or ".." in clean_name or "/" in clean_name or "\\" in clean_name:
            return None

        secret_path = self.secrets_dir / clean_name
        if not secret_path.is_file():
            return None

        try:
            st = secret_path.stat()
        except OSError:
            return None

        now = time.monotonic()
        with self._lock:
            cached = self._cache.get(clean_name)
            if cached is not None:
                val, loaded_at, mtime, size = cached
                if (
                    (now - loaded_at < self.ttl_seconds)
                    and (st.st_mtime == mtime)
                    and (st.st_size == size)
                ):
                    return val

        # Permission check on POSIX systems
        if self.enforce_permissions and os.name != "nt":
            mode = st.st_mode & 0o777
            if (st.st_mode & 0o077) != 0:
                raise PermissionError(
                    f"Insecure permissions {oct(mode)} on secret file '{secret_path}'. "
                    "Must be 0400 or 0600 (§58, Req 20.3)."
                )

        try:
            content = secret_path.read_text(encoding="utf-8").strip()
        except OSError:
            return None

        with self._lock:
            self._cache[clean_name] = (content, now, st.st_mtime, st.st_size)

        return content

    def get_rotating(self, name: str) -> RotatingSecret | None:
        """Retrieve active secret and expiring previous secret with timestamp validation."""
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
