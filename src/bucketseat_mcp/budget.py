"""Per-user and global budget & rate-limit accounting for BucketSeat MCP.

Tracks API calls, live Playwright/CDP browser sessions, and estimated USD cost per UTC day.
Prevents runaway agent loops from hammering ticketing providers or burning browser compute.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone

from .access_control import UserPolicy
from .schemas import BudgetSnapshot

# Conservative internal unit costs (USD) used for budget governance & agent guardrails.
COST_API_CALL_USD = 0.002
COST_PLAYWRIGHT_SESSION_USD = 0.035
COST_CDP_SESSION_USD = 0.015
COST_CACHE_HIT_USD = 0.0


class BudgetExceededError(RuntimeError):
    """Raised when a user or global daily call, browser-session, or USD budget is exhausted."""


@dataclass
class _UsageBucket:
    day_key: str
    calls: int = 0
    browser_sessions: int = 0
    cost_usd: float = 0.0


@dataclass
class BudgetLedger:
    global_daily_usd_limit: float = 50.0
    _users: dict[str, _UsageBucket] = field(default_factory=dict)
    _global: _UsageBucket = field(default_factory=lambda: _UsageBucket(day_key=""))

    @staticmethod
    def _today() -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%d")

    def _bucket_for(self, user_id: str) -> _UsageBucket:
        today = self._today()
        if self._global.day_key != today:
            self._global = _UsageBucket(day_key=today)
        bucket = self._users.get(user_id)
        if bucket is None or bucket.day_key != today:
            bucket = _UsageBucket(day_key=today)
            self._users[user_id] = bucket
        return bucket

    def check_and_reserve(
        self,
        policy: UserPolicy,
        *,
        uses_browser: bool = False,
        estimated_cost_usd: float = COST_API_CALL_USD,
    ) -> None:
        bucket = self._bucket_for(policy.user_id)
        if bucket.calls + 1 > policy.daily_calls_limit:
            raise BudgetExceededError(
                f"Daily call limit reached for '{policy.user_id}' ({bucket.calls}/{policy.daily_calls_limit})."
            )
        if uses_browser and bucket.browser_sessions + 1 > policy.daily_browser_sessions_limit:
            raise BudgetExceededError(
                f"Daily live browser session limit reached for '{policy.user_id}' "
                f"({bucket.browser_sessions}/{policy.daily_browser_sessions_limit})."
            )
        if bucket.cost_usd + estimated_cost_usd > policy.daily_budget_usd + 1e-9:
            raise BudgetExceededError(
                f"Daily USD budget reached for '{policy.user_id}' "
                f"(${bucket.cost_usd:.3f}/${policy.daily_budget_usd:.2f})."
            )
        if self._global.cost_usd + estimated_cost_usd > self.global_daily_usd_limit + 1e-9:
            raise BudgetExceededError(
                f"Global daily MCP budget reached (${self._global.cost_usd:.3f}/${self.global_daily_usd_limit:.2f})."
            )

        bucket.calls += 1
        self._global.calls += 1
        if uses_browser:
            bucket.browser_sessions += 1
            self._global.browser_sessions += 1
        bucket.cost_usd = round(bucket.cost_usd + estimated_cost_usd, 6)
        self._global.cost_usd = round(self._global.cost_usd + estimated_cost_usd, 6)

    def snapshot(self, policy: UserPolicy) -> BudgetSnapshot:
        bucket = self._bucket_for(policy.user_id)
        remaining = max(0.0, round(policy.daily_budget_usd - bucket.cost_usd, 4))
        return BudgetSnapshot(
            user_id=policy.user_id,
            role=policy.role,
            calls_used=bucket.calls,
            calls_limit=policy.daily_calls_limit,
            browser_sessions_used=bucket.browser_sessions,
            browser_sessions_limit=policy.daily_browser_sessions_limit,
            estimated_cost_usd=round(bucket.cost_usd, 4),
            budget_limit_usd=policy.daily_budget_usd,
            remaining_usd=remaining,
        )
