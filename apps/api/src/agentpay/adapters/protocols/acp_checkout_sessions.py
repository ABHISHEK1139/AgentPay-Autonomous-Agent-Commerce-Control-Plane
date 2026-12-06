"""ACP Checkout Sessions Service and Resource Handlers (§18.2, §18.3, ADR-0016).

Implements the ACP 2026-04-17 checkout-session lifecycle:
- create session (POST /checkout_sessions)
- retrieve session (GET /checkout_sessions/{id})
- update session (POST /checkout_sessions/{id})
- complete session (POST /checkout_sessions/{id}/complete)
- cancel session (POST /checkout_sessions/{id}/cancel)
- expire session (POST /checkout_sessions/{id}/expire)

Catalog pricing is enforced from CommerceRepository (§48).
Client item prices in request bodies are ignored.
"""

from __future__ import annotations

import hashlib
import uuid
from contextlib import AbstractContextManager, nullcontext
from datetime import UTC, datetime, timedelta
from typing import Any

from agentpay.application.ports.acp_session_port import AcpCheckoutSessionRepository
from agentpay.application.ports.cart_port import CartRepository
from agentpay.application.use_cases.purchase_flow import CartCheckoutResult, PurchaseOrchestrator
from agentpay.domain.action_request import ActionRequest, AuthorizationMode, Intent, ResourceRef
from agentpay.domain.cart import Cart, CartStatus
from agentpay.domain.errors import InvalidCommerceError
from agentpay.domain.evidence import Evidence, EvidenceSource, EvidenceSourceType, EvidenceType
from agentpay.domain.protocols.acp import AcpCheckoutSession, AcpSessionStatus

SUPPORTED_ACP_API_VERSIONS = frozenset({"2026-04-17"})


class AcpSessionError(Exception):
    """Base error for ACP checkout session lifecycle failures."""

    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


class AcpSessionNotFoundError(AcpSessionError):
    def __init__(self, session_id: str) -> None:
        super().__init__("SESSION_NOT_FOUND", f"ACP checkout session '{session_id}' not found.")


class AcpUnsupportedApiVersionError(AcpSessionError):
    def __init__(self, version: str | None) -> None:
        super().__init__(
            "UNSUPPORTED_PROTOCOL_VERSION",
            f"Unsupported API-Version '{version}'. Supported: {sorted(SUPPORTED_ACP_API_VERSIONS)}",
        )


class AcpSessionStateError(AcpSessionError):
    def __init__(self, message: str, code: str = "INVALID_SESSION_STATE") -> None:
        super().__init__(code, message)


class AcpCheckoutSessionService:
    """Service orchestrating ACP 2026-04-17 checkout sessions over AgentPay Carts."""

    def __init__(
        self,
        session_repo: AcpCheckoutSessionRepository,
        cart_repo: CartRepository,
        orchestrator: PurchaseOrchestrator,
    ) -> None:
        self.session_repo = session_repo
        self.cart_repo = cart_repo
        self.orchestrator = orchestrator

    def create_session(
        self,
        tenant_id: str,
        principal_id: str,
        agent_id: str,
        items: list[dict[str, Any]],
        ttl_seconds: int = 3600,
        api_version: str = "2026-04-17",
    ) -> tuple[AcpCheckoutSession, Cart]:
        """Create a new checkout session and backing cart, enforcing catalog pricing (§48)."""
        if api_version not in SUPPORTED_ACP_API_VERSIONS:
            raise AcpUnsupportedApiVersionError(api_version)

        cart = self.orchestrator.create_cart(
            tenant_id=tenant_id,
            agent_id=agent_id,
            principal_id=principal_id,
        )

        for idx, item in enumerate(items):
            variant_id = str(item.get("variant_id") or item.get("product_id") or "").strip()
            if not variant_id:
                raise AcpSessionError(
                    "MALFORMED_PAYLOAD", f"Item #{idx} missing variant_id/product_id"
                )
            raw_qty = item.get("quantity", 1)
            if isinstance(raw_qty, bool) or not isinstance(raw_qty, int) or raw_qty <= 0:
                raise AcpSessionError(
                    "MALFORMED_PAYLOAD", f"Item #{idx} quantity must be a positive integer"
                )
            self.orchestrator.add_cart_item(
                tenant_id=tenant_id,
                cart_id=cart.cart_id,
                variant_id=variant_id,
                quantity=raw_qty,
            )

        updated_cart = self.cart_repo.get(tenant_id, cart.cart_id)
        if updated_cart is None:
            raise InvalidCommerceError(f"Cart '{cart.cart_id}' unexpectedly missing after creation")

        now = datetime.now(UTC)
        session_id = f"cs_{uuid.uuid4().hex[:16]}"
        session = AcpCheckoutSession(
            tenant_id=tenant_id,
            session_id=session_id,
            cart_id=updated_cart.cart_id,
            status=AcpSessionStatus.OPEN.value,
            api_version=api_version,
            created_at=now,
            updated_at=now,
            expires_at=now + timedelta(seconds=ttl_seconds),
        )
        self.session_repo.save(tenant_id, session)
        return session, updated_cart

    def get_session(self, tenant_id: str, session_id: str) -> tuple[AcpCheckoutSession, Cart]:
        """Retrieve an ACP checkout session and its backing cart."""
        session = self.session_repo.get(tenant_id, session_id)
        if session is None:
            raise AcpSessionNotFoundError(session_id)

        now = datetime.now(UTC)
        if session.is_open and session.is_expired(now):
            session = session.with_status(AcpSessionStatus.EXPIRED, updated_at=now)
            self.session_repo.save(tenant_id, session)

        cart = self.cart_repo.get(tenant_id, session.cart_id)
        if cart is None:
            raise InvalidCommerceError(
                f"Backing cart '{session.cart_id}' not found for session '{session_id}'"
            )

        return session, cart

    def update_session(
        self,
        tenant_id: str,
        session_id: str,
        items: list[dict[str, Any]] | None = None,
    ) -> tuple[AcpCheckoutSession, Cart]:
        """Update items in an active checkout session, re-pricing against the catalog (§48)."""
        session, cart = self.get_session(tenant_id, session_id)
        if not session.is_open:
            raise AcpSessionStateError(
                f"Cannot update session '{session_id}' in status '{session.status}'"
            )

        if items is not None:
            # Validate every requested line before mutating anything (F-61, ADR-0025).
            parsed_lines = _parse_requested_lines(items)
            with self._cart_lock(tenant_id, cart.cart_id):
                snapshot = self.cart_repo.get(tenant_id, cart.cart_id)
                if snapshot is None:
                    raise InvalidCommerceError(
                        f"Backing cart '{cart.cart_id}' unexpectedly missing"
                    )
                try:
                    for existing_item in list(snapshot.items):
                        self.orchestrator.remove_cart_item(
                            tenant_id, cart.cart_id, existing_item.variant_id
                        )
                    for variant_id, quantity in parsed_lines:
                        self.orchestrator.add_cart_item(
                            tenant_id=tenant_id,
                            cart_id=cart.cart_id,
                            variant_id=variant_id,
                            quantity=quantity,
                        )
                except Exception:
                    # A rejected update leaves the original cart unchanged. Restore only while
                    # the cart is still ACTIVE: a concurrent cancel/expire claim must win.
                    current = self.cart_repo.get(tenant_id, cart.cart_id)
                    if current is not None and current.status is CartStatus.ACTIVE:
                        self.cart_repo.save(tenant_id, snapshot)
                    raise

        updated_cart = self.cart_repo.get(tenant_id, cart.cart_id)
        if updated_cart is None:
            raise InvalidCommerceError(f"Backing cart '{cart.cart_id}' unexpectedly missing")

        now = datetime.now(UTC)
        session = session.with_status(session.status, updated_at=now)
        self.session_repo.save(tenant_id, session)
        return session, updated_cart

    def complete_session(
        self,
        tenant_id: str,
        session_id: str,
        payment_data: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> tuple[AcpCheckoutSession, CartCheckoutResult]:
        """Execute checkout and payment for session via PurchaseOrchestrator."""
        session, cart = self.get_session(tenant_id, session_id)
        if not session.is_open:
            raise AcpSessionStateError(
                f"Cannot complete session '{session_id}' with status '{session.status}'",
                code="CANNOT_COMPLETE_SESSION",
            )
        if session.is_expired():
            raise AcpSessionStateError(
                f"Cannot complete expired session '{session_id}'", code="SESSION_EXPIRED"
            )

        # Record payment token reference evidence (never store raw token/PAN, §40)
        evidence_repo = getattr(self.orchestrator, "_evidence_repo", None)
        if payment_data and evidence_repo is not None:
            tok_type = str(payment_data.get("type", "delegated_vault_token"))
            token_val = str(payment_data.get("token", payment_data.get("payment_data", "")))
            tok_hash = hashlib.sha256(token_val.encode("utf-8")).hexdigest()
            ev = Evidence(
                evidence_id=f"ev_acp_{uuid.uuid4().hex[:12]}",
                tenant_id=tenant_id,
                resource_id=f"cart_{cart.cart_id}",
                field_name="payment_token_ref",
                value=tok_hash,
                evidence_type=EvidenceType.MERCHANT,
                source=EvidenceSource(
                    type=EvidenceSourceType.EXTERNAL_API, id="acp_client", name=tok_type
                ),
                observed_at=datetime.now(UTC),
            )
            evidence_repo.save(tenant_id, ev)

        # Calculate total from catalog
        cart_payload = self.orchestrator.get_cart_payload(tenant_id, cart.cart_id)
        total_minor = (cart_payload.get("total_minor") if cart_payload else 0) or 0
        total_curr = cart_payload.get("currency") if cart_payload else None
        if not isinstance(total_curr, str) or not total_curr.strip():
            raise AcpSessionError(
                "MISSING_CURRENCY", "Cannot complete a cart without an explicit currency"
            )
        from agentpay.domain.money import Money

        cart_total = Money(total_minor, total_curr)

        action = ActionRequest(
            action_id=f"act_acp_{session.session_id}",
            tenant_id=tenant_id,
            principal_id=cart.principal_id,
            agent_id=cart.agent_id,
            domain="commerce",
            action="purchase",
            resource=ResourceRef(type="cart", id=cart.cart_id),
            requested_at=datetime.now(UTC),
            intent=Intent(
                purpose=f"ACP Checkout Session {session.session_id}", budget_max=cart_total
            ),
            amount=cart_total,
            authorization_mode=AuthorizationMode.AUTONOMOUS,
        )

        result = self.orchestrator.execute_cart_purchase(
            action=action,
            tenant_id=tenant_id,
            cart_id=cart.cart_id,
            idempotency_key=idempotency_key,
        )

        now = datetime.now(UTC)
        if result.status.value in ("COMPLETED", "PAID") or result.orders:
            session = session.with_status(AcpSessionStatus.COMPLETED, updated_at=now)
            self.session_repo.save(tenant_id, session)

        return session, result

    def cancel_session(self, tenant_id: str, session_id: str) -> tuple[AcpCheckoutSession, Cart]:
        """Cancel an open checkout session.

        The backing cart is taken out of ACTIVE with the atomic checkout claim before the
        session is marked canceled, so a concurrent ``complete`` either already holds the
        claim (this cancel fails with CHECKOUT_IN_PROGRESS) or finds the cart abandoned and
        cannot charge it (F-61, ADR-0025).
        """
        session, cart = self.get_session(tenant_id, session_id)
        if session.status == AcpSessionStatus.COMPLETED.value:
            raise AcpSessionStateError(
                f"Cannot cancel completed session '{session_id}'", code="CANNOT_CANCEL_COMPLETED"
            )
        now = datetime.now(UTC)
        cart = self._retire_backing_cart(
            tenant_id, session_id, cart, now=now, completed_code="CANNOT_CANCEL_COMPLETED"
        )
        session = session.with_status(AcpSessionStatus.CANCELED, updated_at=now)
        self.session_repo.save(tenant_id, session)
        return session, cart

    def expire_session(self, tenant_id: str, session_id: str) -> tuple[AcpCheckoutSession, Cart]:
        """Explicitly expire a checkout session and abandon its backing cart (F-61)."""
        session, cart = self.get_session(tenant_id, session_id)
        if session.status == AcpSessionStatus.COMPLETED.value:
            raise AcpSessionStateError(
                f"Cannot expire completed session '{session_id}'", code="CANNOT_EXPIRE_COMPLETED"
            )
        now = datetime.now(UTC)
        cart = self._retire_backing_cart(
            tenant_id, session_id, cart, now=now, completed_code="CANNOT_EXPIRE_COMPLETED"
        )
        session = session.with_status(AcpSessionStatus.EXPIRED, updated_at=now)
        self.session_repo.save(tenant_id, session)
        return session, cart

    def _retire_backing_cart(
        self,
        tenant_id: str,
        session_id: str,
        cart: Cart,
        *,
        now: datetime,
        completed_code: str,
    ) -> Cart:
        """Atomically move an ACTIVE backing cart to ABANDONED, failing if checkout owns it."""
        if cart.status is CartStatus.ACTIVE:
            claim_id = f"acp_retire_{uuid.uuid4().hex}"
            if self.cart_repo.claim_for_checkout(tenant_id, cart.cart_id, claim_id, now=now):
                claimed = self.cart_repo.get(tenant_id, cart.cart_id)
                if claimed is None:
                    raise InvalidCommerceError(
                        f"Backing cart '{cart.cart_id}' unexpectedly missing"
                    )
                abandoned = claimed.mark_active(now=now).abandon(now=now)
                self.cart_repo.save(tenant_id, abandoned)
                return abandoned
            refreshed = self.cart_repo.get(tenant_id, cart.cart_id)
            if refreshed is None:
                raise InvalidCommerceError(f"Backing cart '{cart.cart_id}' unexpectedly missing")
            cart = refreshed
        if cart.status is CartStatus.PROCESSING:
            raise AcpSessionStateError(
                f"Checkout of session '{session_id}' is in progress; retry after it finishes",
                code="CHECKOUT_IN_PROGRESS",
            )
        if cart.status is CartStatus.CHECKED_OUT:
            raise AcpSessionStateError(
                f"Session '{session_id}' cart has already been checked out", code=completed_code
            )
        return cart

    def _cart_lock(self, tenant_id: str, cart_id: str) -> AbstractContextManager[Any]:
        """Return the orchestrator's per-cart lock (reentrant) or a no-op context."""
        lock_factory = getattr(self.orchestrator, "_cart_checkout_lock", None)
        if lock_factory is None:
            return nullcontext()
        lock: AbstractContextManager[Any] = lock_factory(tenant_id, cart_id)
        return lock


def _parse_requested_lines(items: list[dict[str, Any]]) -> list[tuple[str, int]]:
    """Validate ACP request line items into (variant_id, quantity) pairs before any mutation."""
    lines: list[tuple[str, int]] = []
    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            raise AcpSessionError("MALFORMED_PAYLOAD", f"Item #{idx} must be an object")
        variant_id = str(item.get("variant_id") or item.get("product_id") or "").strip()
        if not variant_id:
            raise AcpSessionError("MALFORMED_PAYLOAD", f"Item #{idx} missing variant_id/product_id")
        raw_qty = item.get("quantity", 1)
        if isinstance(raw_qty, bool) or not isinstance(raw_qty, int) or raw_qty <= 0:
            raise AcpSessionError(
                "MALFORMED_PAYLOAD", f"Item #{idx} quantity must be a positive integer"
            )
        lines.append((variant_id, raw_qty))
    return lines


def to_acp_session_payload(
    session: AcpCheckoutSession,
    cart: Cart,
    orchestrator: PurchaseOrchestrator | None = None,
) -> dict[str, Any]:
    """Format AcpCheckoutSession and Cart into standard ACP 2026-04-17 wire representation."""
    cart_payload = (
        orchestrator.get_cart_payload(session.tenant_id, cart.cart_id)
        if orchestrator is not None
        else None
    )

    if cart_payload is not None:
        raw_items = cart_payload.get("items", [])
        line_items = [
            {
                "product_id": item.get("product_id") or "",
                "variant_id": item.get("variant_id") or "",
                "title": item.get("name") or "",
                "sku": item.get("sku") or "",
                "quantity": item.get("quantity") or 1,
                "unit_price_minor": item.get("unit_price_minor") or 0,
                "currency": item.get("currency").lower()
                if isinstance(item.get("currency"), str) and item.get("currency")
                else None,
                "line_total_minor": item.get("line_total_minor") or 0,
            }
            for item in raw_items
        ]
        total_minor = cart_payload.get("total_minor") or 0
        raw_currency = cart_payload.get("currency")
        currency = raw_currency.lower() if isinstance(raw_currency, str) and raw_currency else None
    else:
        line_items = [
            {
                "product_id": getattr(item, "product_id", getattr(item, "variant_id", "")),
                "variant_id": item.variant_id,
                "title": getattr(item, "title", getattr(item, "name", "")),
                "sku": getattr(item, "sku", ""),
                "quantity": item.quantity,
                "unit_price_minor": getattr(getattr(item, "unit_price", None), "minor_units", 0),
                "currency": getattr(getattr(item, "unit_price", None), "currency", None),
                "line_total_minor": getattr(getattr(item, "line_total", None), "minor_units", 0),
            }
            for item in cart.items
        ]
        total_minor = getattr(getattr(cart, "total", None), "minor_units", 0)
        currency = getattr(getattr(cart, "total", None), "currency", None)
        if isinstance(currency, str):
            currency = currency.lower()

    return {
        "id": session.session_id,
        "object": "checkout_session",
        "status": session.status,
        "api_version": session.api_version,
        "created_at": int(session.created_at.timestamp()),
        "updated_at": int(session.updated_at.timestamp()),
        "expires_at": int(session.expires_at.timestamp()),
        "cart": {
            "id": cart.cart_id,
            "items": line_items,
            "total_minor": total_minor,
            "currency": currency,
        },
        "buyer": {
            "principal_id": cart.principal_id,
            "agent_id": cart.agent_id,
            "tenant_id": session.tenant_id,
        },
        "merchant_id": cart.merchant_id,
    }
