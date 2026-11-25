"""Regression reproduction for Finding F-32 (Task 6.1).

Validates: Requirements 2.2, 2.3, 4.2, 10.1, §10.
Issue: PaymentReconciler accesses private _order_repo._orders attribute directly.
"""

from __future__ import annotations

import inspect

from agentpay.application.services.reconciliation_service import PaymentReconciler


def test_f32_reconciler_never_accesses_private_orders_attribute() -> None:
    """F-32: PaymentReconciler must interact with OrderRepository solely through formal port methods."""
    src = inspect.getsource(PaymentReconciler.reconcile_webhook_event)
    assert "_orders" not in src, (
        "PaymentReconciler still accesses private _orders attribute of order_repo"
    )
