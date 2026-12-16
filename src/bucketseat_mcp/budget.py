"""Per-user and global budget & rate-limit accounting backed by local SQLite StateStore.

Tracks API calls, live Playwright/CDP browser sessions, and estimated USD cost per UTC day.
Cache hits cost $0.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone

from .access_control import UserPolicy
from .schemas import BudgetSnapshot
from .storage import StateStore

COST_API_CALL_USD = 0.002
COST_PLAYWRIGHT_SESSION_USD = 0.035
COST_CDP_SESSION_USD = 0.015
COST_CACHE_HIT_USD = 0.0


class BudgetExceededError(RuntimeError):
    """Raised when a user or global daily call, browser-session, or USD budget is exhausted."""


@dataclass
class BudgetLedger:
    global_daily_usd_limit: float = 50.0
    store: StateStore = field(default_factory=lambda: StateStore(":memory:"))

    @staticmethod
    def _today() -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%d")

    def check_and_reserve(
        self,
        policy: UserPolicy,
        *,
        uses_browser: bool = False,
        estimated_cost_usd: float = COST_API_CALL_USD,
    ) -> None:
        today = self._today()
        user_scope = f"user:{policy.user_id}"
        u_calls, u_browser, u_cost = self.store.get_usage(today, user_scope)
        _, _, g_cost = self.store.get_usage(today, "global")

        if u_calls + 1 > policy.daily_calls_limit:
            raise BudgetExceededError(
                f"Daily call limit reached for '{policy.user_id}' ({u_calls}/{policy.daily_calls_limit})."
            )
        if uses_browser and u_browser + 1 > policy.daily_browser_sessions_limit:
            raise BudgetExceededError(
                f"Daily live browser session limit reached for '{policy.user_id}' "
                f"({u_browser}/{policy.daily_browser_sessions_limit})."
            )
        if u_cost + estimated_cost_usd > policy.daily_budget_usd + 1e-9:
            raise BudgetExceededError(
                f"Daily USD budget reached for '{policy.user_id}' "
                f"(${u_cost:.3f}/${policy.daily_budget_usd:.2f})."
            )
        if g_cost + estimated_cost_usd > self.global_daily_usd_limit + 1e-9:
            raise BudgetExceededError(
                f"Global daily MCP budget reached (${g_cost:.3f}/${self.global_daily_usd_limit:.2f})."
            )

        b_inc = 1 if uses_browser else 0
        self.store.add_usage(today, user_scope, calls=1, browser_sessions=b_inc, cost_usd=estimated_cost_usd)
        self.store.add_usage(today, "global", calls=1, browser_sessions=b_inc, cost_usd=estimated_cost_usd)

    def snapshot(self, policy: UserPolicy) -> BudgetSnapshot:
        today = self._today()
        u_calls, u_browser, u_cost = self.store.get_usage(today, f"user:{policy.user_id}")
        remaining = max(0.0, round(policy.daily_budget_usd - u_cost, 4))
        return BudgetSnapshot(
            user_id=policy.user_id,
            role=policy.role,
            calls_used=u_calls,
            calls_limit=policy.daily_calls_limit,
            browser_sessions_used=u_browser,
            browser_sessions_limit=policy.daily_browser_sessions_limit,
            estimated_cost_usd=round(u_cost, 4),
            budget_limit_usd=policy.daily_budget_usd,
            remaining_usd=remaining,
        )
