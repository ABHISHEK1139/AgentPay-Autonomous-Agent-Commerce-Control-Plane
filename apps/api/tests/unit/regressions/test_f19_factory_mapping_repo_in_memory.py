"""Regression reproduction for Finding F-19 (Task 6.1).

Validates: Requirements 2.2, 2.3, 4.1, 8.1.
Issue: create_app fails to instantiate SqlAlchemyProviderTransactionMappingRepository
when database_url is provided, falling back to in-memory repository and losing mappings across restarts.
"""

from __future__ import annotations

from pathlib import Path

from agentpay.api.factory import create_app
from agentpay.infrastructure.database.repositories.provider_mapping_repository import (
    SqlAlchemyProviderTransactionMappingRepository,
)


def test_f19_create_app_wires_sqlalchemy_provider_mapping_repo(tmp_path: Path) -> None:
    """F-19: create_app with database_url must wire SqlAlchemyProviderTransactionMappingRepository."""
    db_file = tmp_path / "f19_test.db"
    db_url = f"sqlite:///{db_file}"

    app = create_app(database_url=db_url)

    # UNMODIFIED: app.provider_mapping_repo and app.orchestrator._provider_mapping_repo are InMemoryProviderTransactionMappingRepository
    # FIXED: Must be SqlAlchemyProviderTransactionMappingRepository
    assert isinstance(app.provider_mapping_repo, SqlAlchemyProviderTransactionMappingRepository), (
        f"Expected SqlAlchemyProviderTransactionMappingRepository, got {type(app.provider_mapping_repo)}"
    )
    assert isinstance(
        app.orchestrator._provider_mapping_repo, SqlAlchemyProviderTransactionMappingRepository
    )
