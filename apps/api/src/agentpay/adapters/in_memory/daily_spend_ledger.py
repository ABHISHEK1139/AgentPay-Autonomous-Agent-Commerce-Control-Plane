"""Public in-memory daily spend adapter for hermetic composition (F-40)."""

from agentpay.application.services.daily_spend_service import LocalDailySpendLedger


class InMemoryDailySpendLedger(LocalDailySpendLedger):
    """Compatibility adapter around the application-owned local ledger."""
