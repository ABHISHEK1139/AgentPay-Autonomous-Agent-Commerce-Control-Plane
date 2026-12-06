"""F-51: audit chain append must be serialized across repository instances and processes."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from agentpay.domain.audit import GENESIS_HASH, AuditEvent, AuditEventType
from agentpay.domain.errors import InvalidAuditEventError
from agentpay.infrastructure.database.models import Base
from agentpay.infrastructure.database.repositories.audit_ledger import SqlAlchemyAuditRepository


def test_audit_chain_append_is_safe_across_independent_repositories(tmp_path: Path) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'f51_audit.db'}")
    Base.metadata.create_all(engine)
    session_a = sessionmaker(bind=engine)
    session_b = sessionmaker(bind=engine)
    repo_a = SqlAlchemyAuditRepository(session_a)
    repo_b = SqlAlchemyAuditRepository(session_b)
    barrier = threading.Barrier(20)

    def append(index: int) -> None:
        barrier.wait()
        repo = repo_a if index % 2 == 0 else repo_b
        repo.record_event(
            event_type=AuditEventType.ACTION_REQUESTED,
            action_id=f"act_{index}",
            tenant_id="tenant_01",
            actor="audit_probe",
            data={"index": index},
        )

    with ThreadPoolExecutor(max_workers=20) as pool:
        list(pool.map(append, range(20)))

    events = repo_a.get_events("tenant_01")
    assert len(events) == 20
    assert repo_b.verify_chain("tenant_01"), (
        "independent repository instances forked the audit hash chain"
    )
    engine.dispose()


def test_direct_audit_append_rejects_invalid_hash_and_predecessor(tmp_path: Path) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'f51_invalid_append.db'}")
    Base.metadata.create_all(engine)
    repo = SqlAlchemyAuditRepository(sessionmaker(bind=engine))
    event = AuditEvent(
        event_id="evt_forged",
        tenant_id="tenant_01",
        actor="audit_probe",
        event_type=AuditEventType.ACTION_REQUESTED,
        timestamp=datetime.now(UTC),
        data={"action": "purchase"},
        previous_event_hash=GENESIS_HASH,
        event_hash="not-a-valid-event-hash",
    )

    with pytest.raises(InvalidAuditEventError):
        repo.append(event)

    assert repo.list_events("tenant_01") == []
    assert repo.verify_chain("tenant_01")
    engine.dispose()
