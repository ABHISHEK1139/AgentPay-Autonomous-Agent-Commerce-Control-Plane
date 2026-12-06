"""SQLAlchemy implementation of ProviderWebhookEventRepository port (§42, §49, §61, AP-003)."""

from __future__ import annotations

import uuid

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from agentpay.application.ports.payment_port import ProviderWebhookEventRepository
from agentpay.domain.payments import (
    TRANSIENT_WEBHOOK_ERROR_CODES,
    ProviderWebhookEvent,
    WebhookEventStatus,
)
from agentpay.infrastructure.database.models.provider_webhook_event import (
    ProviderWebhookEventModel,
)
from agentpay.infrastructure.database.repositories.base import BaseSqlAlchemyRepository


class SqlAlchemyProviderWebhookEventRepository(
    BaseSqlAlchemyRepository, ProviderWebhookEventRepository
):
    """SQLAlchemy-backed repository for ProviderWebhookEvent persistence and atomic deduplication."""

    def __init__(self, session_or_factory: sessionmaker[Session] | Session) -> None:
        super().__init__(session_or_factory)

    def get(self, event_pk: str) -> ProviderWebhookEvent | None:
        with self._session() as session:
            model = session.get(ProviderWebhookEventModel, event_pk)
            return model.to_domain() if model is not None else None

    def find_by_provider_event(
        self,
        provider: str,
        event_id: str,
        provider_account_id: str = "",
    ) -> ProviderWebhookEvent | None:
        acc_id = provider_account_id or ""
        with self._session() as session:
            stmt = select(ProviderWebhookEventModel).where(
                ProviderWebhookEventModel.provider == provider,
                ProviderWebhookEventModel.event_id == event_id,
            )
            if acc_id:
                stmt = stmt.where(ProviderWebhookEventModel.provider_account_id == acc_id)
            model = session.scalar(stmt)
            if model is None and not acc_id:
                model = session.scalar(
                    select(ProviderWebhookEventModel).where(
                        ProviderWebhookEventModel.provider == provider,
                        ProviderWebhookEventModel.event_id == event_id,
                    )
                )
            return model.to_domain() if model is not None else None

    def save(self, event: ProviderWebhookEvent) -> None:
        with self._session() as session:
            existing = session.get(ProviderWebhookEventModel, event.id)
            if existing is None:
                acc_id = event.provider_account_id or ""
                stmt = select(ProviderWebhookEventModel).where(
                    ProviderWebhookEventModel.provider == event.provider,
                    ProviderWebhookEventModel.provider_account_id == acc_id,
                    ProviderWebhookEventModel.event_id == event.event_id,
                )
                existing = session.scalar(stmt)
            if existing is None:
                session.add(ProviderWebhookEventModel.from_domain(event))
                session.commit()
                return
            # Status transitions are an atomic compare-and-set. Checking an ORM
            # snapshot and then writing by primary key alone lets a delayed handler
            # overwrite a newer terminal status after waiting on a row lock.
            if event.status is WebhookEventStatus.PROCESSING:
                return
            result = session.execute(
                update(ProviderWebhookEventModel)
                .where(
                    ProviderWebhookEventModel.id == existing.id,
                    ProviderWebhookEventModel.status == WebhookEventStatus.PROCESSING.value,
                    ProviderWebhookEventModel.attempt_count == event.attempt_count,
                    ProviderWebhookEventModel.payload_hash == event.payload_hash,
                )
                .values(
                    status=event.status.value,
                    attempt_count=event.attempt_count,
                    last_error_code=event.last_error_code,
                    entity_reference=event.entity_reference,
                    updated_at=event.updated_at,
                    provider_account_id=event.provider_account_id or "",
                    event_type=event.event_type,
                    payload_hash=event.payload_hash,
                    trace_id=event.trace_id,
                    delivery_id=event.delivery_id,
                    replay_identity_version=event.replay_identity_version,
                )
            )
            if getattr(result, "rowcount", 0) == 1:
                session.commit()

    @staticmethod
    def _claim_failed_retry(
        session: Session, model: ProviderWebhookEventModel, event: ProviderWebhookEvent
    ) -> tuple[ProviderWebhookEvent, bool]:
        """Claim only the failed row generation that was observed by this caller."""
        retried = event.mark_processing()
        payload_hash_filter = (
            ProviderWebhookEventModel.payload_hash.is_(None)
            if event.payload_hash is None
            else ProviderWebhookEventModel.payload_hash == event.payload_hash
        )
        error_filter = (
            ProviderWebhookEventModel.last_error_code.is_(None)
            if event.last_error_code is None
            else ProviderWebhookEventModel.last_error_code == event.last_error_code
        )
        result = session.execute(
            update(ProviderWebhookEventModel)
            .where(
                ProviderWebhookEventModel.id == event.id,
                ProviderWebhookEventModel.status == WebhookEventStatus.FAILED.value,
                ProviderWebhookEventModel.attempt_count == event.attempt_count,
                payload_hash_filter,
                error_filter,
            )
            .values(
                status=retried.status.value,
                attempt_count=retried.attempt_count,
                last_error_code=retried.last_error_code,
                updated_at=retried.updated_at,
            )
        )
        if getattr(result, "rowcount", 0) == 1:
            session.commit()
            return retried, True

        session.rollback()
        refreshed = session.get(ProviderWebhookEventModel, model.id)
        return (refreshed.to_domain() if refreshed is not None else event), False

    def claim_for_reconciliation(
        self, event_pk: str, attempt_count: int, payload_hash: str | None
    ) -> bool:
        """Lock the current processing generation until its settlement commits."""
        with self._session() as session:
            model = session.scalar(
                select(ProviderWebhookEventModel)
                .where(ProviderWebhookEventModel.id == event_pk)
                .with_for_update()
            )
            return bool(
                model is not None
                and model.status == WebhookEventStatus.PROCESSING.value
                and model.attempt_count == attempt_count
                and model.payload_hash == payload_hash
            )

    def finalize_reconciliation(
        self,
        event_pk: str,
        attempt_count: int,
        payload_hash: str | None,
        entity_reference: str | None,
        quarantine_reason: str | None = None,
    ) -> bool:
        """Finalize only the locked processing generation inside settlement's transaction."""
        with self._session() as session:
            model = session.scalar(
                select(ProviderWebhookEventModel)
                .where(ProviderWebhookEventModel.id == event_pk)
                .with_for_update()
            )
            if (
                model is None
                or model.status != WebhookEventStatus.PROCESSING.value
                or model.attempt_count != attempt_count
                or model.payload_hash != payload_hash
            ):
                return False
            event = model.to_domain()
            updated = (
                event.mark_quarantined(quarantine_reason)
                if quarantine_reason is not None
                else event.mark_processed(entity_reference)
            )
            model.status = updated.status.value
            model.attempt_count = updated.attempt_count
            model.last_error_code = updated.last_error_code
            model.entity_reference = updated.entity_reference
            model.updated_at = updated.updated_at
            session.flush()
            return True

    def claim_event(
        self,
        provider: str | ProviderWebhookEvent,
        provider_account_id: str = "",
        event_id: str = "",
        payload_hash: str | None = None,
        *,
        event_type: str | None = None,
        trace_id: str | None = None,
        delivery_id: str | None = None,
        replay_identity_version: int = 1,
    ) -> tuple[ProviderWebhookEvent, bool]:
        """Atomically claim a webhook event using database uniqueness constraint.

        Survives multi-process concurrency and restarts.
        """
        if isinstance(provider, ProviderWebhookEvent):
            event = provider
            prov = event.provider
            acc_id = event.provider_account_id or ""
            evt_id = event.event_id
        else:
            prov = provider
            acc_id = provider_account_id or ""
            evt_id = event_id
            event = ProviderWebhookEvent(
                id=f"pwe_{uuid.uuid4().hex[:12]}",
                provider=prov,
                provider_account_id=acc_id,
                event_id=evt_id,
                status=WebhookEventStatus.PROCESSING,
                payload_hash=payload_hash,
                event_type=event_type,
                trace_id=trace_id,
                delivery_id=delivery_id,
                replay_identity_version=replay_identity_version,
            )

        requested_payload_hash = event.payload_hash
        with self._session() as session:
            try:
                model = ProviderWebhookEventModel.from_domain(event)
                session.add(model)
                session.commit()
                return event, True
            except IntegrityError:
                session.rollback()
                stmt = select(ProviderWebhookEventModel).where(
                    ProviderWebhookEventModel.provider == prov,
                    ProviderWebhookEventModel.event_id == evt_id,
                )
                if acc_id:
                    stmt = stmt.where(ProviderWebhookEventModel.provider_account_id == acc_id)
                existing = session.scalar(stmt)
                if existing is not None:
                    event = existing.to_domain()
                    if (
                        event.status == WebhookEventStatus.FAILED
                        and (
                            event.last_error_code in TRANSIENT_WEBHOOK_ERROR_CODES
                            or event.last_error_code == "TEMPORARY_FAILURE"
                        )
                        and event.payload_hash == requested_payload_hash
                    ):
                        return self._claim_failed_retry(session, existing, event)
                    return event, False

                existing_any = session.scalar(
                    select(ProviderWebhookEventModel).where(
                        ProviderWebhookEventModel.provider == prov,
                        ProviderWebhookEventModel.event_id == evt_id,
                    )
                )
                if existing_any is not None:
                    event = existing_any.to_domain()
                    if (
                        event.status == WebhookEventStatus.FAILED
                        and (
                            event.last_error_code in TRANSIENT_WEBHOOK_ERROR_CODES
                            or event.last_error_code == "TEMPORARY_FAILURE"
                        )
                        and event.payload_hash == requested_payload_hash
                    ):
                        return self._claim_failed_retry(session, existing_any, event)
                    return event, False

                existing_pk = session.get(ProviderWebhookEventModel, event.id)
                if existing_pk is not None:
                    event = existing_pk.to_domain()
                    if (
                        event.status == WebhookEventStatus.FAILED
                        and (
                            event.last_error_code in TRANSIENT_WEBHOOK_ERROR_CODES
                            or event.last_error_code == "TEMPORARY_FAILURE"
                        )
                        and event.payload_hash == requested_payload_hash
                    ):
                        return self._claim_failed_retry(session, existing_pk, event)
                    return event, False
                raise

    def mark_processed(
        self,
        provider: str,
        event_id: str,
        entity_reference: str | None = None,
        provider_account_id: str = "",
    ) -> ProviderWebhookEvent | None:
        acc_id = provider_account_id or ""
        with self._session() as session:
            stmt = select(ProviderWebhookEventModel).where(
                ProviderWebhookEventModel.provider == provider,
                ProviderWebhookEventModel.event_id == event_id,
            )
            if acc_id:
                stmt = stmt.where(ProviderWebhookEventModel.provider_account_id == acc_id)
            model = session.scalar(stmt)
            if model is None and not acc_id:
                model = session.scalar(
                    select(ProviderWebhookEventModel).where(
                        ProviderWebhookEventModel.provider == provider,
                        ProviderWebhookEventModel.event_id == event_id,
                    )
                )
            if model is None:
                return None
            domain_ev = model.to_domain().mark_processed(entity_reference)
            result = session.execute(
                update(ProviderWebhookEventModel)
                .where(
                    ProviderWebhookEventModel.id == model.id,
                    ProviderWebhookEventModel.status == model.status,
                    ProviderWebhookEventModel.attempt_count == model.attempt_count,
                )
                .values(
                    status=domain_ev.status.value,
                    entity_reference=domain_ev.entity_reference,
                    last_error_code=None,
                    updated_at=domain_ev.updated_at,
                )
            )
            if getattr(result, "rowcount", 0) != 1:
                return None
            session.commit()
            return domain_ev

    def mark_failed(
        self,
        provider: str,
        event_id: str,
        error_code: str,
        provider_account_id: str = "",
    ) -> ProviderWebhookEvent | None:
        acc_id = provider_account_id or ""
        with self._session() as session:
            stmt = select(ProviderWebhookEventModel).where(
                ProviderWebhookEventModel.provider == provider,
                ProviderWebhookEventModel.event_id == event_id,
            )
            if acc_id:
                stmt = stmt.where(ProviderWebhookEventModel.provider_account_id == acc_id)
            model = session.scalar(stmt)
            if model is None and not acc_id:
                model = session.scalar(
                    select(ProviderWebhookEventModel).where(
                        ProviderWebhookEventModel.provider == provider,
                        ProviderWebhookEventModel.event_id == event_id,
                    )
                )
            if model is None:
                return None
            domain_ev = model.to_domain().mark_failed(error_code)
            result = session.execute(
                update(ProviderWebhookEventModel)
                .where(
                    ProviderWebhookEventModel.id == model.id,
                    ProviderWebhookEventModel.status == model.status,
                    ProviderWebhookEventModel.attempt_count == model.attempt_count,
                )
                .values(
                    status=domain_ev.status.value,
                    last_error_code=domain_ev.last_error_code,
                    updated_at=domain_ev.updated_at,
                )
            )
            if getattr(result, "rowcount", 0) != 1:
                return None
            session.commit()
            return domain_ev

    def mark_quarantined(
        self,
        provider: str,
        event_id: str,
        reason_code: str,
        provider_account_id: str = "",
    ) -> ProviderWebhookEvent | None:
        acc_id = provider_account_id or ""
        with self._session() as session:
            stmt = select(ProviderWebhookEventModel).where(
                ProviderWebhookEventModel.provider == provider,
                ProviderWebhookEventModel.event_id == event_id,
            )
            if acc_id:
                stmt = stmt.where(ProviderWebhookEventModel.provider_account_id == acc_id)
            model = session.scalar(stmt)
            if model is None and not acc_id:
                model = session.scalar(
                    select(ProviderWebhookEventModel).where(
                        ProviderWebhookEventModel.provider == provider,
                        ProviderWebhookEventModel.event_id == event_id,
                    )
                )
            if model is None:
                return None
            domain_ev = model.to_domain().mark_quarantined(reason_code)
            result = session.execute(
                update(ProviderWebhookEventModel)
                .where(
                    ProviderWebhookEventModel.id == model.id,
                    ProviderWebhookEventModel.status == model.status,
                    ProviderWebhookEventModel.attempt_count == model.attempt_count,
                )
                .values(
                    status=domain_ev.status.value,
                    last_error_code=domain_ev.last_error_code,
                    updated_at=domain_ev.updated_at,
                )
            )
            if getattr(result, "rowcount", 0) != 1:
                return None
            session.commit()
            return domain_ev
