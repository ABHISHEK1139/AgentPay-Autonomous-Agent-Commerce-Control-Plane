"""Concurrency regression for durable webhook retry claims."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from agentpay.domain.payments import ProviderWebhookEvent, WebhookEventStatus
from agentpay.infrastructure.database.models import Base
from agentpay.infrastructure.database.models.provider_webhook_event import (
    ProviderWebhookEventModel,
)
from agentpay.infrastructure.database.repositories.webhook_event_repository import (
    SqlAlchemyProviderWebhookEventRepository,
)


def test_only_one_sql_retry_claim_wins(tmp_path: Path) -> None:
    engine = create_engine(
        f"sqlite:///{tmp_path / 'webhooks.db'}", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    seed = SqlAlchemyProviderWebhookEventRepository(factory)
    event = ProviderWebhookEvent(
        id="pwe_retry_race",
        provider="stripe",
        event_id="evt_retry_race",
        status=WebhookEventStatus.FAILED,
        received_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
        attempt_count=1,
        last_error_code="TEMPORARY_FAILURE",
    )
    seed.save(event)

    def claim() -> bool:
        repository = SqlAlchemyProviderWebhookEventRepository(factory)
        _, won = repository.claim_event(provider="stripe", event_id="evt_retry_race")
        return won

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda _: claim(), range(2)))
    assert results.count(True) == 1
    final = seed.find_by_provider_event("stripe", "evt_retry_race")
    assert final is not None
    assert final.status is WebhookEventStatus.PROCESSING
    assert final.attempt_count == 2
    engine.dispose()


def test_stale_sql_claim_cannot_overwrite_a_newer_processing_generation(tmp_path: Path) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'webhook_stale_claim.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    repo = SqlAlchemyProviderWebhookEventRepository(factory)
    original, created = repo.claim_event(
        provider="stripe",
        event_id="evt_stale_claim",
        payload_hash="payload-hash",
    )
    assert created
    repo.save(original.mark_failed("TEMPORARY_FAILURE"))
    retried, claimed = repo.claim_event(
        provider="stripe",
        event_id="evt_stale_claim",
        payload_hash="payload-hash",
    )
    assert claimed and retried.attempt_count == original.attempt_count + 1

    repo.save(original.mark_failed("STALE_HANDLER_FAILURE"))

    current = repo.find_by_provider_event("stripe", "evt_stale_claim")
    assert current is not None
    assert current.status is WebhookEventStatus.PROCESSING
    assert current.attempt_count == retried.attempt_count
    engine.dispose()


def test_sql_transient_retry_rejects_payload_hash_change(tmp_path: Path) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'webhook_retry_payload_hash.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    repo = SqlAlchemyProviderWebhookEventRepository(factory)
    event, created = repo.claim_event(
        provider="stripe",
        event_id="evt_retry_payload_hash",
        payload_hash="original-hash",
    )
    assert created
    repo.save(event.mark_failed("RECONCILIATION_FAILED"))

    changed, claimed = repo.claim_event(
        provider="stripe",
        event_id="evt_retry_payload_hash",
        payload_hash="different-hash",
    )

    assert not claimed
    assert changed.status is WebhookEventStatus.FAILED
    assert changed.attempt_count == event.attempt_count
    assert changed.payload_hash == "original-hash"
    engine.dispose()


def test_sql_retry_claim_does_not_claim_a_newer_failed_generation(tmp_path: Path) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'webhook_stale_failed_generation.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    repo = SqlAlchemyProviderWebhookEventRepository(factory)
    original = ProviderWebhookEvent(
        id="pwe_stale_failed_generation",
        provider="stripe",
        event_id="evt_stale_failed_generation",
        status=WebhookEventStatus.FAILED,
        attempt_count=1,
        last_error_code="TEMPORARY_FAILURE",
        payload_hash="same-payload",
    )
    repo.save(original)

    # This is the event snapshot a delayed retry handler read before another worker
    # failed a later claim generation.
    stale_snapshot = original
    with factory() as session:
        current = session.get(ProviderWebhookEventModel, original.id)
        assert current is not None
        current.attempt_count = 2
        current.last_error_code = "RECONCILIATION_FAILED"
        session.commit()

    with factory() as session:
        current = session.get(ProviderWebhookEventModel, original.id)
        assert current is not None
        returned, claimed = repo._claim_failed_retry(session, current, stale_snapshot)

    assert not claimed
    assert returned.status is WebhookEventStatus.FAILED
    assert returned.attempt_count == 2
    assert returned.last_error_code == "RECONCILIATION_FAILED"
    engine.dispose()
