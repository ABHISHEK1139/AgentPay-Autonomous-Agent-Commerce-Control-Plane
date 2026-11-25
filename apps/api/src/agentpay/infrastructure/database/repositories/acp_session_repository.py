"""SQLAlchemy implementation of AcpCheckoutSessionRepository port (§18.2, §49, §50, ADR-0016)."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from agentpay.application.ports.acp_session_port import AcpCheckoutSessionRepository
from agentpay.domain.errors import CrossTenantAccessError
from agentpay.domain.protocols.acp import AcpCheckoutSession
from agentpay.infrastructure.database.models.protocol_session import AcpCheckoutSessionModel
from agentpay.infrastructure.database.repositories.base import BaseSqlAlchemyRepository


class SqlAlchemyAcpCheckoutSessionRepository(
    BaseSqlAlchemyRepository, AcpCheckoutSessionRepository
):
    """SQLAlchemy-backed repository for ACP checkout sessions with strict tenant scoping."""

    def __init__(self, session_or_factory: sessionmaker[Session] | Session) -> None:
        super().__init__(session_or_factory)

    def get(self, tenant_id: str, session_id: str) -> AcpCheckoutSession | None:
        with self._session() as session:
            stmt = select(AcpCheckoutSessionModel).where(
                AcpCheckoutSessionModel.tenant_id == tenant_id,
                AcpCheckoutSessionModel.session_id == session_id,
            )
            model = session.scalar(stmt)
            if model is None:
                return None
            return model.to_domain()

    def get_by_cart_id(self, tenant_id: str, cart_id: str) -> AcpCheckoutSession | None:
        with self._session() as session:
            stmt = select(AcpCheckoutSessionModel).where(
                AcpCheckoutSessionModel.tenant_id == tenant_id,
                AcpCheckoutSessionModel.cart_id == cart_id,
            )
            model = session.scalar(stmt)
            if model is None:
                return None
            return model.to_domain()

    def save(self, tenant_id: str, session: AcpCheckoutSession) -> None:
        if session.tenant_id != tenant_id:
            raise CrossTenantAccessError(
                f"Session tenant '{session.tenant_id}' does not match partition '{tenant_id}'"
            )

        with self._session() as db_session:
            stmt = select(AcpCheckoutSessionModel).where(
                AcpCheckoutSessionModel.tenant_id == tenant_id,
                AcpCheckoutSessionModel.session_id == session.session_id,
            )
            existing = db_session.scalar(stmt)
            if existing is None:
                db_session.add(AcpCheckoutSessionModel.from_domain(session))
            else:
                existing.cart_id = session.cart_id
                existing.status = session.status
                existing.api_version = session.api_version
                existing.updated_at = session.updated_at
                existing.expires_at = session.expires_at
            db_session.commit()
