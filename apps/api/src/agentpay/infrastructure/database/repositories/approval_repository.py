"""SQLAlchemy implementation of ApprovalRepository port (§20, §49, §50)."""

from __future__ import annotations

import threading
from datetime import UTC, datetime

from sqlalchemy import CursorResult, select, update
from sqlalchemy.orm import Session, sessionmaker

from agentpay.application.ports.approval_port import ApprovalRepository
from agentpay.domain.approval import (
    Approval,
    ApprovalAlreadyConsumedError,
    ApprovalBinding,
    ApprovalStatus,
)
from agentpay.domain.errors import (
    ApprovalBindingMismatchError,
    ApprovalConcurrencyError,
    ApprovalExpiredError,
    CrossTenantAccessError,
    InvalidCommerceError,
)
from agentpay.domain.money import Money
from agentpay.infrastructure.database.models.approval import ApprovalModel
from agentpay.infrastructure.database.repositories.base import BaseSqlAlchemyRepository


class SqlAlchemyApprovalRepository(BaseSqlAlchemyRepository, ApprovalRepository):
    """SQLAlchemy-backed repository for Approval entities with exact binding fields."""

    def __init__(self, session_or_factory: sessionmaker[Session] | Session) -> None:
        super().__init__(session_or_factory)
        self._lock = threading.RLock()

    def get(self, tenant_id: str, approval_id: str) -> Approval | None:
        with self._lock, self._session() as session:
            stmt = select(ApprovalModel).where(
                ApprovalModel.tenant_id == tenant_id,
                ApprovalModel.approval_id == approval_id,
            )
            model = session.scalar(stmt)
            if model is None:
                return None
            return self._to_domain(model)

    def save(
        self,
        tenant_id: str,
        approval: Approval,
        *,
        expected_status: ApprovalStatus | None = None,
    ) -> None:
        if approval.tenant_id != tenant_id:
            raise CrossTenantAccessError(
                f"Approval tenant '{approval.tenant_id}' does not match context '{tenant_id}'"
            )

        with self._lock, self._session() as session:
            if expected_status is not None:
                # Conditional write: only transition if the stored row is still in the
                # status the caller read. This is atomic across processes, unlike an
                # in-process lock or an ORM read-modify-write.
                stmt = (
                    update(ApprovalModel)
                    .where(
                        ApprovalModel.approval_id == approval.approval_id,
                        ApprovalModel.tenant_id == tenant_id,
                        ApprovalModel.status == expected_status.value,
                    )
                    .values(
                        status=approval.status.value,
                        approver_id=approval.approver_id,
                        decided_at=approval.decided_at,
                        reason=approval.reason,
                        expires_at=approval.expires_at,
                        execution_expires_at=approval.execution_expires_at,
                    )
                )
                res = session.execute(stmt)
                session.commit()
                rowcount = res.rowcount if isinstance(res, CursorResult) else 0
                if rowcount == 0:
                    session.expire_all()
                    current = session.scalar(
                        select(ApprovalModel).where(
                            ApprovalModel.tenant_id == tenant_id,
                            ApprovalModel.approval_id == approval.approval_id,
                        )
                    )
                    found = current.status if current is not None else "MISSING"
                    raise ApprovalConcurrencyError(
                        f"Approval '{approval.approval_id}' was modified concurrently "
                        f"(expected status '{expected_status.value}', found '{found}')"
                    )
                return

            stmt_lookup = select(ApprovalModel).where(
                ApprovalModel.tenant_id == tenant_id,
                ApprovalModel.approval_id == approval.approval_id,
            )
            model = session.scalar(stmt_lookup)
            if model is None:
                model = ApprovalModel(
                    approval_id=approval.approval_id,
                    tenant_id=approval.tenant_id,
                    action_id=approval.binding.action_id,
                    amount_minor=approval.binding.amount.minor_units,
                    currency=approval.binding.currency,
                    merchant_id=approval.binding.merchant_id,
                    resource_id=approval.binding.resource_id,
                    action_version=approval.binding.action_version,
                    status=approval.status.value,
                    requested_at=approval.requested_at,
                    approver_id=approval.approver_id,
                    decided_at=approval.decided_at,
                    reason=approval.reason,
                    expires_at=approval.expires_at,
                    execution_expires_at=approval.execution_expires_at,
                    intent_purpose=approval.intent_purpose,
                    agent_id=approval.binding.agent_id,
                    principal_id=approval.binding.principal_id,
                )
                session.add(model)
            else:
                if model.tenant_id != tenant_id:
                    raise CrossTenantAccessError(
                        f"Existing approval tenant '{model.tenant_id}' does not match partition '{tenant_id}'"
                    )
                model.status = approval.status.value
                model.approver_id = approval.approver_id
                model.decided_at = approval.decided_at
                model.reason = approval.reason
                model.expires_at = approval.expires_at
                model.execution_expires_at = approval.execution_expires_at
                model.intent_purpose = approval.intent_purpose
                model.agent_id = approval.binding.agent_id
                model.principal_id = approval.binding.principal_id
            session.commit()

    def list_for_action(self, tenant_id: str, action_id: str) -> list[Approval]:
        with self._lock, self._session() as session:
            stmt = (
                select(ApprovalModel)
                .where(
                    ApprovalModel.tenant_id == tenant_id,
                    ApprovalModel.action_id == action_id,
                )
                .order_by(ApprovalModel.requested_at)
            )
            models = session.scalars(stmt).all()
            return [self._to_domain(m) for m in models]

    def list_pending(self, tenant_id: str) -> list[Approval]:
        """List all pending approval requests strictly within a tenant partition (§49, §50)."""
        with self._lock, self._session() as session:
            stmt = (
                select(ApprovalModel)
                .where(
                    ApprovalModel.status == ApprovalStatus.PENDING.value,
                    ApprovalModel.tenant_id == tenant_id,
                )
                .order_by(ApprovalModel.requested_at)
            )
            models = session.scalars(stmt).all()
            return [self._to_domain(m) for m in models]

    def list_all_pending_for_maintenance(self) -> list[Approval]:
        """List pending approvals across all partitions strictly for background maintenance (§49)."""
        with self._lock, self._session() as session:
            stmt = (
                select(ApprovalModel)
                .where(ApprovalModel.status == ApprovalStatus.PENDING.value)
                .order_by(ApprovalModel.requested_at)
            )
            models = session.scalars(stmt).all()
            return [self._to_domain(m) for m in models]

    def atomic_consume(self, tenant_id: str, approval_id: str) -> Approval:
        """Atomically verify and transition approval to CONSUMED under transaction (§20, §177 Vector 10)."""
        now = datetime.now(UTC)
        with self._lock, self._session() as session:
            stmt = (
                update(ApprovalModel)
                .where(
                    ApprovalModel.tenant_id == tenant_id,
                    ApprovalModel.approval_id == approval_id,
                    ApprovalModel.status == ApprovalStatus.APPROVED.value,
                    ApprovalModel.execution_expires_at.is_not(None),
                    ApprovalModel.execution_expires_at > now,
                )
                .values(status=ApprovalStatus.CONSUMED.value)
            )
            res = session.execute(stmt)
            session.commit()
            rowcount = res.rowcount if isinstance(res, CursorResult) else 0
            if rowcount == 0:
                # Inspect why update matched 0 rows:
                session.expire_all()
                check_stmt = select(ApprovalModel).where(
                    ApprovalModel.tenant_id == tenant_id,
                    ApprovalModel.approval_id == approval_id,
                )
                model = session.scalar(check_stmt)
                if model is None:
                    raise InvalidCommerceError(
                        f"Approval '{approval_id}' not found in tenant '{tenant_id}'"
                    )
                if model.status == ApprovalStatus.CONSUMED.value:
                    raise ApprovalAlreadyConsumedError(
                        f"Approval '{approval_id}' has already been consumed"
                    )
                if model.status == ApprovalStatus.APPROVED.value:
                    deadline = model.execution_expires_at
                    if deadline is None:
                        session.execute(
                            update(ApprovalModel)
                            .where(
                                ApprovalModel.tenant_id == tenant_id,
                                ApprovalModel.approval_id == approval_id,
                                ApprovalModel.status == ApprovalStatus.APPROVED.value,
                            )
                            .values(
                                status=ApprovalStatus.EXPIRED.value,
                                reason="Approval has no execution deadline",
                            )
                        )
                        session.commit()
                        raise ApprovalExpiredError("Approval has no execution deadline")
                    if deadline.tzinfo is None:
                        deadline = deadline.replace(tzinfo=UTC)
                    if deadline <= now:
                        session.execute(
                            update(ApprovalModel)
                            .where(
                                ApprovalModel.tenant_id == tenant_id,
                                ApprovalModel.approval_id == approval_id,
                                ApprovalModel.status == ApprovalStatus.APPROVED.value,
                            )
                            .values(
                                status=ApprovalStatus.EXPIRED.value,
                                reason="Approval execution window expired",
                            )
                        )
                        session.commit()
                        raise ApprovalExpiredError("Approval execution window has expired")
                raise ApprovalBindingMismatchError(
                    f"Approval is in status '{model.status}', not APPROVED"
                )
            # Retrieve consumed model to convert to domain entity:
            session.expire_all()
            get_stmt = select(ApprovalModel).where(
                ApprovalModel.tenant_id == tenant_id,
                ApprovalModel.approval_id == approval_id,
            )
            consumed_model = session.scalar(get_stmt)
            if consumed_model is None:
                raise InvalidCommerceError(
                    f"Approval '{approval_id}' not found in tenant '{tenant_id}'"
                )
            domain_entity = self._to_domain(consumed_model)
            if domain_entity.status != ApprovalStatus.CONSUMED:
                domain_entity = domain_entity.consume()
            return domain_entity

    def _to_domain(self, model: ApprovalModel) -> Approval:
        req_at = model.requested_at
        if req_at.tzinfo is None:
            req_at = req_at.replace(tzinfo=UTC)
        dec_at = model.decided_at
        if dec_at is not None and dec_at.tzinfo is None:
            dec_at = dec_at.replace(tzinfo=UTC)
        expires_at = model.expires_at
        if expires_at is not None and expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=UTC)
        execution_expires_at = model.execution_expires_at
        if execution_expires_at is not None and execution_expires_at.tzinfo is None:
            execution_expires_at = execution_expires_at.replace(tzinfo=UTC)

        binding = ApprovalBinding(
            action_id=model.action_id,
            amount=Money(model.amount_minor, model.currency),
            merchant_id=model.merchant_id,
            resource_id=model.resource_id,
            currency=model.currency,
            action_version=model.action_version,
            tenant_id=model.tenant_id,
            agent_id=model.agent_id,
            principal_id=model.principal_id,
        )
        return Approval(
            approval_id=model.approval_id,
            tenant_id=model.tenant_id,
            binding=binding,
            status=ApprovalStatus(model.status),
            requested_at=req_at,
            approver_id=model.approver_id,
            decided_at=dec_at,
            reason=model.reason,
            expires_at=expires_at,
            execution_expires_at=execution_expires_at,
            intent_purpose=model.intent_purpose,
        )
