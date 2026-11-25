"""Regression reproduction for Finding F-30 (Task 6.1).

Validates: Requirements 2.2, 2.3, 4.1, 1.4.
Issue: find_by_provider_transaction drops provider filter when empty, returning arbitrary matches.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from agentpay.domain.payments import ProviderTransactionMapping
from agentpay.infrastructure.database.models import Base
from agentpay.infrastructure.database.repositories.provider_mapping_repository import (
    SqlAlchemyProviderTransactionMappingRepository,
)


def test_f30_mapping_lookup_rejects_empty_provider(tmp_path: Path) -> None:
    """F-30: find_by_provider_transaction must reject empty provider and not drop filter."""
    engine = create_engine(f"sqlite:///{tmp_path / 'f30.db'}")
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine)
    repo = SqlAlchemyProviderTransactionMappingRepository(session_factory)

    mapping = ProviderTransactionMapping(
        mapping_id="map_f30_01",
        tenant_id="tenant_01",
        attempt_id="att_01",
        provider="razorpay",
        provider_payment_id="tx_shared_999",
    )
    repo.save(mapping)

    # UNMODIFIED: provider="" drops the provider condition and returns mapping!
    # FIXED: Must raise ValueError, never drop provider filter
    with pytest.raises(ValueError, match="provider must not be empty"):
        repo.find_by_provider_transaction(provider="", provider_transaction_id="tx_shared_999")
