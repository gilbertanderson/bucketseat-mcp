"""Core BucketSeat MCP service orchestrating ACL, SQLite budgets & audit logs, caching, circuit breakers, and hybrid extractors."""

from __future__ import annotations

import os
import time
from collections.abc import Awaitable, Callable

from .access_control import AccessController, AccessDeniedError, Role
from .budget import (
    COST_API_CALL_USD,
    COST_CDP_SESSION_USD,
    COST_PLAYWRIGHT_SESSION_USD,
    BudgetExceededError,
    BudgetLedger,
)
from .fault_tolerance import ProviderCircuitBreaker, TtlCache, retry_async
from .providers.alamo import fetch_alamo_seat_map_api
from .providers.cdp_tabs import OpenTicketingTab, list_open_cdp_ticketing_tabs
from .providers.demo import build_demo_seat_map
from .providers.live_session import LiveSessionResult, capture_live_seat_map
from .providers.url_router import ALLOWED_HOSTS, ParsedTicketingUrl, UnsupportedUrlError, parse_ticketing_url
from .schemas import (
    LiveSeatMapResponse,
    OpticalMetrics,
    ProviderHealthItem,
    ProviderId,
    SeatMapGrid,
    SessionMode,
    utc_now_iso,
)
from .scoring import analyze_seat_map, compute_optical_metrics, status_from_summary
from .storage import AuditRecord, StateStore

LiveCaptureFn = Callable[..., Awaitable[LiveSessionResult]]
AlamoFetchFn = Callable[[str, str, str], Awaitable[SeatMapGrid | None]]
ListTabsFn = Callable[[str | None], Awaitable[list[OpenTicketingTab]]]


class BucketSeatMcpService:
    """Stateful read-only application service shared by the MCPServer and the FastAPI HTTP bridge."""

    def __init__(
        self,
        *,
        store: StateStore | None = None,
        acl: AccessController | None = None,
        budget: BudgetLedger | None = None,
        breaker: ProviderCircuitBreaker | None = None,
        cache: TtlCache[LiveSeatMapResponse] | None = None,
        live_capture_fn: LiveCaptureFn | None = None,
        alamo_fetch_fn: AlamoFetchFn | None = None,
        list_tabs_fn: ListTabsFn | None = None,
        seat_map_ttl_seconds: float = 90.0,
    ) -> None:
        self.store = store or StateStore()
        self.acl = acl or AccessController()
        self.budget = budget or BudgetLedger(store=self.store)
        self.breaker = breaker or ProviderCircuitBreaker(failure_threshold=3, cooldown_seconds=60.0)
        self.cache = cache or TtlCache(max_entries=256)
        self._live_capture = live_capture_fn or capture_live_seat_map
        self._alamo_fetch = alamo_fetch_fn or fetch_alamo_seat_map_api
        self._list_tabs = list_tabs_fn or list_open_cdp_ticketing_tabs
        self._seat_map_ttl = seat_map_ttl_seconds

    def _audit(
        self,
        *,
        started_monotonic: float,
        user_id: str,
        role: str,
        resp: LiveSeatMapResponse,
        cost_usd: float,
    ) -> LiveSeatMapResponse:
        latency_ms = max(0, int((time.monotonic() - started_monotonic) * 1000))
        self.store.append_audit(
            AuditRecord(
                ts=utc_now_iso(),
                user_id=user_id,
                role=role,
                provider_id=resp.provider_id,
                transport=resp.transport,
                outcome=resp.outcome,
                latency_ms=latency_ms,
                cost_usd=cost_usd,
                url=resp.booking_url,
                message=resp.message,
            )
        )
        return resp

    def _enrich(
        self,
        *,
        parsed: ParsedTicketingUrl,
        grid: SeatMapGrid,
        title: str,
        venue_name: str,
        party_size: int,
        transport: str,
        message: str | None = None,
    ) -> LiveSeatMapResponse:
        summary = analyze_seat_map(grid, party_size)
        status = status_from_summary(summary, party_size)
        optics: OpticalMetrics | None = None
        if summary.best_block and summary.best_block.seat_ids:
            mid_id = summary.best_block.seat_ids[len(summary.best_block.seat_ids) // 2]
            cell = next((c for c in grid.cells if c.id == mid_id), None)
            if cell is not None:
                optics = compute_optical_metrics(cell, grid.rows, grid.cols, grid.venue_template)
        return LiveSeatMapResponse(
            outcome="ok",
            provider_id=parsed.provider_id,
            provider_name=parsed.provider_name,
            transport=transport,  # type: ignore[arg-type]
            title=title,
            venue_name=venue_name,
            booking_url=parsed.url,
            status=status,
            seat_map=grid,
            seat_summary=summary,
            best_seat_optics=optics,
            checked_at=utc_now_iso(),
            from_cache=False,
            message=message,
        )

    async def inspect_live_seat_map(
        self,
        url: str,
        *,
        party_size: int = 2,
        session_mode: SessionMode = "auto",
        user_id: str = "local-dev",
        role_override: Role | None = None,
        cdp_url: str | None = None,
    ) -> LiveSeatMapResponse:
        t0 = time.monotonic()
        party = max(1, min(8, int(party_size)))
        try:
            parsed = parse_ticketing_url(url)
        except UnsupportedUrlError as exc:
            resp = LiveSeatMapResponse(
                outcome="denied",
                provider_id="demo",
                provider_name="Unsupported URL",
                transport="mcp",
                title="Invalid or unsupported ticketing URL",
                venue_name="",
                booking_url=url,
                status="unverified",
                message=str(exc),
            )
            return self._audit(started_monotonic=t0, user_id=user_id, role=role_override or "unknown", resp=resp, cost_usd=0.0)

        try:
            policy = self.acl.authorize_inspect(user_id, parsed.provider_id, session_mode, role_override=role_override)
        except AccessDeniedError as exc:
            resp = LiveSeatMapResponse(
                outcome="denied",
                provider_id=parsed.provider_id,
                provider_name=parsed.provider_name,
                transport="mcp",
                title=parsed.provider_name,
                venue_name=parsed.provider_name,
                booking_url=parsed.url,
                status="unverified",
                message=str(exc),
            )
            return self._audit(started_monotonic=t0, user_id=user_id, role=role_override or "denied", resp=resp, cost_usd=0.0)

        # 1. Cache lookup (zero budget cost on cache hits)
        cache_key = f"{parsed.url}|{party}|{session_mode}"
        cached = self.cache.get(cache_key)
        if cached is not None:
            copy = cached.model_copy(deep=True)
            copy.outcome = "cached"
            copy.from_cache = True
            if copy.seat_map is not None:
                copy.seat_map.source.from_cache = True
            copy.budget = self.budget.snapshot(policy)
            return self._audit(started_monotonic=t0, user_id=policy.user_id, role=policy.role, resp=copy, cost_usd=0.0)

        # 2. Circuit breaker check
        if self.breaker.is_open(parsed.provider_id):
            _, _, last_err = self.breaker.info(parsed.provider_id)
            resp = LiveSeatMapResponse(
                outcome="degraded",
                provider_id=parsed.provider_id,
                provider_name=parsed.provider_name,
                transport="mcp",
                title=parsed.provider_name,
                venue_name=parsed.provider_name,
                booking_url=parsed.url,
                status="unverified",
                message=f"Circuit breaker open for {parsed.provider_name} ({last_err or 'recent failures'}). Retry after cooldown.",
                budget=self.budget.snapshot(policy),
            )
            return self._audit(started_monotonic=t0, user_id=policy.user_id, role=policy.role, resp=resp, cost_usd=0.0)

        # 3. Demo fixture (`demo://`)
        if parsed.provider_id == "demo":
            try:
                self.budget.check_and_reserve(policy, uses_browser=False, estimated_cost_usd=0.0)
            except BudgetExceededError as exc:
                resp = LiveSeatMapResponse(
                    outcome="denied",
                    provider_id="demo",
                    provider_name=parsed.provider_name,
                    transport="demo",
                    title=parsed.provider_name,
                    venue_name=parsed.provider_name,
                    booking_url=parsed.url,
                    status="unverified",
                    message=str(exc),
                    budget=self.budget.snapshot(policy),
                )
                return self._audit(started_monotonic=t0, user_id=policy.user_id, role=policy.role, resp=resp, cost_usd=0.0)
            title, venue, grid = build_demo_seat_map(parsed.session_id or "cinema", parsed.venue_template)
            resp = self._enrich(
                parsed=parsed,
                grid=grid,
                title=title,
                venue_name=venue,
                party_size=party,
                transport="demo",
                message="Deterministic demo fixture returned (explicitly marked demo).",
            )
            resp.budget = self.budget.snapshot(policy)
            self.cache.set(cache_key, resp, ttl_seconds=self._seat_map_ttl)
            return self._audit(started_monotonic=t0, user_id=policy.user_id, role=policy.role, resp=resp, cost_usd=0.0)

        # 4. Direct JSON API fast path (Alamo Drafthouse when cinemaId + sessionId are in the URL)
        if parsed.provider_id == "alamo" and parsed.cinema_id and parsed.session_id and session_mode in ("auto", "api_only"):
            try:
                self.budget.check_and_reserve(policy, uses_browser=False, estimated_cost_usd=COST_API_CALL_USD)
            except BudgetExceededError as exc:
                resp = LiveSeatMapResponse(
                    outcome="denied",
                    provider_id=parsed.provider_id,
                    provider_name=parsed.provider_name,
                    transport="api",
                    title=parsed.provider_name,
                    venue_name=parsed.provider_name,
                    booking_url=parsed.url,
                    status="unverified",
                    message=str(exc),
                    budget=self.budget.snapshot(policy),
                )
                return self._audit(started_monotonic=t0, user_id=policy.user_id, role=policy.role, resp=resp, cost_usd=0.0)
            try:
                grid = await retry_async(
                    lambda: self._alamo_fetch(parsed.cinema_id or "", parsed.session_id or "", parsed.url),
                    attempts=2,
                )
                if grid is not None:
                    self.breaker.record_success(parsed.provider_id)
                    resp = self._enrich(
                        parsed=parsed,
                        grid=grid,
                        title="Alamo Drafthouse Live Showing",
                        venue_name="Alamo Drafthouse Cinema",
                        party_size=party,
                        transport="api",
                        message="Fetched live seat map directly from Alamo JSON API.",
                    )
                    resp.budget = self.budget.snapshot(policy)
                    self.cache.set(cache_key, resp, ttl_seconds=self._seat_map_ttl)
                    return self._audit(
                        started_monotonic=t0,
                        user_id=policy.user_id,
                        role=policy.role,
                        resp=resp,
                        cost_usd=COST_API_CALL_USD,
                    )
            except Exception as exc:
                self.breaker.record_failure(parsed.provider_id, str(exc))
                if session_mode == "api_only":
                    resp = LiveSeatMapResponse(
                        outcome="degraded",
                        provider_id=parsed.provider_id,
                        provider_name=parsed.provider_name,
                        transport="api",
                        title=parsed.provider_name,
                        venue_name=parsed.provider_name,
                        booking_url=parsed.url,
                        status="unverified",
                        message=f"Direct Alamo API failed: {exc}",
                        budget=self.budget.snapshot(policy),
                    )
                    return self._audit(
                        started_monotonic=t0,
                        user_id=policy.user_id,
                        role=policy.role,
                        resp=resp,
                        cost_usd=COST_API_CALL_USD,
                    )

        if session_mode == "api_only":
            resp = LiveSeatMapResponse(
                outcome="session_required",
                provider_id=parsed.provider_id,
                provider_name=parsed.provider_name,
                transport="api",
                title=parsed.provider_name,
                venue_name=parsed.provider_name,
                booking_url=parsed.url,
                status="unverified",
                message=f"{parsed.provider_name} requires an interactive browser session (use session_mode='playwright' or 'cdp').",
                budget=self.budget.snapshot(policy),
            )
            return self._audit(started_monotonic=t0, user_id=policy.user_id, role=policy.role, resp=resp, cost_usd=0.0)

        # 5. Hybrid live browser session: prefer Chrome CDP if configured & authorized, else Playwright headless
        configured_cdp = cdp_url or os.getenv("BUCKETSEAT_CDP_URL")
        use_cdp = session_mode == "cdp" or (session_mode == "auto" and bool(configured_cdp) and policy.allow_cdp)

        if use_cdp and not policy.allow_cdp:
            resp = LiveSeatMapResponse(
                outcome="denied",
                provider_id=parsed.provider_id,
                provider_name=parsed.provider_name,
                transport="chrome_cdp",
                title=parsed.provider_name,
                venue_name=parsed.provider_name,
                booking_url=parsed.url,
                status="unverified",
                message="Chrome CDP attach requires admin role.",
                budget=self.budget.snapshot(policy),
            )
            return self._audit(started_monotonic=t0, user_id=policy.user_id, role=policy.role, resp=resp, cost_usd=0.0)
        if not use_cdp and not policy.allow_playwright:
            resp = LiveSeatMapResponse(
                outcome="denied",
                provider_id=parsed.provider_id,
                provider_name=parsed.provider_name,
                transport="playwright_session",
                title=parsed.provider_name,
                venue_name=parsed.provider_name,
                booking_url=parsed.url,
                status="unverified",
                message=f"User '{policy.user_id}' (role={policy.role}) cannot launch live browser sessions for {parsed.provider_name}.",
                budget=self.budget.snapshot(policy),
            )
            return self._audit(started_monotonic=t0, user_id=policy.user_id, role=policy.role, resp=resp, cost_usd=0.0)

        cost = COST_CDP_SESSION_USD if use_cdp else COST_PLAYWRIGHT_SESSION_USD
        try:
            self.budget.check_and_reserve(policy, uses_browser=True, estimated_cost_usd=cost)
        except BudgetExceededError as exc:
            resp = LiveSeatMapResponse(
                outcome="denied",
                provider_id=parsed.provider_id,
                provider_name=parsed.provider_name,
                transport="chrome_cdp" if use_cdp else "playwright_session",
                title=parsed.provider_name,
                venue_name=parsed.provider_name,
                booking_url=parsed.url,
                status="unverified",
                message=str(exc),
                budget=self.budget.snapshot(policy),
            )
            return self._audit(started_monotonic=t0, user_id=policy.user_id, role=policy.role, resp=resp, cost_usd=0.0)

        try:
            session_res = await self._live_capture(parsed, use_cdp=use_cdp, cdp_url=configured_cdp)
        except Exception as exc:
            self.breaker.record_failure(parsed.provider_id, str(exc))
            resp = LiveSeatMapResponse(
                outcome="degraded",
                provider_id=parsed.provider_id,
                provider_name=parsed.provider_name,
                transport="chrome_cdp" if use_cdp else "playwright_session",
                title=parsed.provider_name,
                venue_name=parsed.provider_name,
                booking_url=parsed.url,
                status="unverified",
                message=f"Live session failed: {exc}",
                budget=self.budget.snapshot(policy),
            )
            return self._audit(started_monotonic=t0, user_id=policy.user_id, role=policy.role, resp=resp, cost_usd=cost)

        if session_res.bot_gate_reason:
            resp = LiveSeatMapResponse(
                outcome="captcha_blocked",
                provider_id=parsed.provider_id,
                provider_name=parsed.provider_name,
                transport=session_res.transport,  # type: ignore[arg-type]
                title=session_res.title,
                venue_name=session_res.venue_name,
                booking_url=parsed.url,
                status="unverified",
                message=session_res.bot_gate_reason,
                budget=self.budget.snapshot(policy),
            )
            return self._audit(started_monotonic=t0, user_id=policy.user_id, role=policy.role, resp=resp, cost_usd=cost)

        if session_res.grid is None:
            resp = LiveSeatMapResponse(
                outcome="session_required",
                provider_id=parsed.provider_id,
                provider_name=parsed.provider_name,
                transport=session_res.transport,  # type: ignore[arg-type]
                title=session_res.title,
                venue_name=session_res.venue_name,
                booking_url=parsed.url,
                status="unverified",
                message=session_res.note or "No active seat map detected on this page.",
                budget=self.budget.snapshot(policy),
            )
            return self._audit(started_monotonic=t0, user_id=policy.user_id, role=policy.role, resp=resp, cost_usd=cost)

        self.breaker.record_success(parsed.provider_id)
        resp = self._enrich(
            parsed=parsed,
            grid=session_res.grid,
            title=session_res.title,
            venue_name=session_res.venue_name,
            party_size=party,
            transport=session_res.transport,
            message=session_res.note,
        )
        resp.budget = self.budget.snapshot(policy)
        self.cache.set(cache_key, resp, ttl_seconds=self._seat_map_ttl)
        return self._audit(started_monotonic=t0, user_id=policy.user_id, role=policy.role, resp=resp, cost_usd=cost)

    async def list_active_browser_tabs(
        self,
        *,
        user_id: str = "local-dev",
        role_override: Role | None = None,
        cdp_url: str | None = None,
    ) -> dict:
        """Admin-only read-only discovery of open Atom/Fandango/Alamo/TM/StubHub Chrome tabs."""
        try:
            self.acl.authorize_admin(user_id, role_override=role_override)
        except AccessDeniedError as exc:
            return {"outcome": "denied", "tabs": [], "message": str(exc)}
        try:
            tabs = await self._list_tabs(cdp_url)
            return {"outcome": "ok", "tabs": [t.to_wire() for t in tabs]}
        except Exception as exc:
            return {
                "outcome": "degraded",
                "tabs": [],
                "message": f"Chrome CDP not reachable ({exc}). Launch Chrome with --remote-debugging-port=9222.",
            }

    def get_audit_log(
        self,
        *,
        limit: int = 25,
        user_id: str = "local-dev",
        role_override: Role | None = None,
    ) -> dict:
        policy = self.acl.resolve(user_id, role_override=role_override)
        scope_user = None if policy.role == "admin" else policy.user_id
        return {
            "role": policy.role,
            "entries": self.store.list_audit(limit=limit, user_id=scope_user),
        }

    def provider_health(self) -> list[ProviderHealthItem]:
        seen: set[ProviderId] = set()
        items: list[ProviderHealthItem] = []
        for _, pid, _, _, direct_api in ALLOWED_HOSTS:
            if pid in seen:
                continue
            seen.add(pid)
            state, failures, last_err = self.breaker.info(pid)
            items.append(
                ProviderHealthItem(
                    provider_id=pid,
                    circuit_state=state,
                    failures=failures,
                    last_error=last_err,
                    supports_direct_api=direct_api,
                    supports_browser_session=True,
                )
            )
        return items
