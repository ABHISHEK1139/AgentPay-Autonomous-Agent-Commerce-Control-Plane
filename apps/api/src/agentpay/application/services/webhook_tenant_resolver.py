"""Webhook tenant resolution service (§39, §41, §49, ADR-0008, Req 4)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from agentpay.application.ports.payment_port import (
        ProviderTransactionMappingRepository,
    )


@dataclass(frozen=True, slots=True)
class Mapped:
    tenant_id: str
    attempt_id: str


@dataclass(frozen=True, slots=True)
class Unmapped:
    pass


@dataclass(frozen=True, slots=True)
class Ambiguous:
    count: int


TenantResolution = Mapped | Unmapped | Ambiguous


class WebhookTenantResolver:
    """Resolves tenant and payment attempt exclusively from provider transaction mappings."""

    def __init__(self, mapping_repo: ProviderTransactionMappingRepository) -> None:
        self._mapping_repo = mapping_repo

    def resolve(
        self,
        provider: str,
        provider_payment_id: str | None,
        account_id: str = "",
    ) -> TenantResolution:
        if not provider or not provider.strip():
            return Unmapped()
        if not provider_payment_id or not provider_payment_id.strip():
            return Unmapped()

        clean_provider = provider.strip().lower()
        clean_tx_id = provider_payment_id.strip()
        clean_acct = account_id.strip() if account_id else None

        if hasattr(self._mapping_repo, "find_all_by_provider_transaction"):
            matches = self._mapping_repo.find_all_by_provider_transaction(
                provider=clean_provider,
                provider_transaction_id=clean_tx_id,
                provider_account_id=clean_acct,
            )
        else:
            single = self._mapping_repo.find_by_provider_transaction(
                provider=clean_provider,
                provider_transaction_id=clean_tx_id,
                provider_account_id=clean_acct,
            )
            matches = [single] if single is not None else []

        if not matches:
            return Unmapped()

        distinct_targets = {(m.tenant_id, m.attempt_id) for m in matches}
        if len(distinct_targets) == 1:
            target = next(iter(distinct_targets))
            return Mapped(tenant_id=target[0], attempt_id=target[1])

        return Ambiguous(count=len(distinct_targets))
