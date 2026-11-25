"""Secret providers package (§58, Req 20.3)."""

from __future__ import annotations

from agentpay.security.secrets.file_mount import FileMountSecretProvider

__all__ = ["FileMountSecretProvider"]
