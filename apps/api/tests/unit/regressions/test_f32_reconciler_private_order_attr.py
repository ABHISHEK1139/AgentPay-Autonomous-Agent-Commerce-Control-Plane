"""Regression reproduction for Finding F-32 (Task 6.1).

Validates: Requirements 2.2, 2.3, 4.2, 10.1, §10.
Issue: PaymentReconciler accesses private _order_repo._orders attribute directly.
"""

from __future__ import annotations

import ast
import inspect
import textwrap

import pytest

from agentpay.application.services.reconciliation_service import PaymentReconciler


def _accesses_private_orders(source: str) -> bool:
    """Match attribute access, not harmless method names containing `_orders`."""
    return any(
        isinstance(node, ast.Attribute) and node.attr == "_orders"
        for node in ast.walk(ast.parse(textwrap.dedent(source)))
    )


def test_f32_reconciler_never_accesses_private_orders_attribute() -> None:
    """F-32: Check the entire class, including helpers, for private repository access."""
    assert not _accesses_private_orders(inspect.getsource(PaymentReconciler)), (
        "PaymentReconciler still accesses private _orders attribute of order_repo"
    )


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("self._order_repo._orders.get(key)", True),
        ("repo._orders = {}", True),
        ("orders = repo._orders", True),
        ("self._settle_refunded_orders(tenant_id, orders)", False),
        ("repo.find_all_by_payment_attempt(tenant_id, attempt_id)", False),
    ],
)
def test_private_orders_checker_matches_attribute_access(source: str, expected: bool) -> None:
    assert _accesses_private_orders(source) is expected
