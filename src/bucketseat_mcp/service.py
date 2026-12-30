"""Core BucketSeat MCP service orchestrating ACL, SQLite budgets & audit logs, caching, circuit breakers, and hybrid extractors."""

from __future__ import annotations

import os
import time
from collections.abc import Awaitable, Callable
from typing import Any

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
from .providers.public_events import (
    build_offline_public_events,
    fetch_seatgeek_events,
    fetch_ticketmaster_events,
    resolve_section_token,
    section_summaries_for_template,
)
from .providers.transport import (
    build_aircraft_seat_map,
    build_train_seat_map,
    fetch_amtraker_train_status,
    live_amtraker_enabled,
    parse_flight_input,
    parse_train_input,
)
from .providers.url_router import (
    ALLOWED_HOSTS,
    ParsedTicketingUrl,
    UnsupportedUrlError,
    is_f1_excluded,
    parse_ticketing_url,
)
from .schemas import (
    Category,
    LiveSeatMapResponse,
    OpticalMetrics,
    ProviderHealthItem,
    ProviderId,
    PublicEventSearchResult,
    PublicEventSummary,
    ResolvedTarget,
    SeatMapGrid,
    SessionMode,
    SourceRef,
    TransportCabinSpec,
    utc_now_iso,
)
from .scoring import analyze_seat_map, compute_optical_metrics, status_from_summary
from .storage import AuditRecord, StateStore

LiveCaptureFn = Callable[..., Awaitable[LiveSessionResult]]
AlamoFetchFn = Callable[[str, str, str], Awaitable[SeatMapGrid | None]]
ListTabsFn = Callable[[str | None], Awaitable[list[OpenTicketingTab]]]
AmtrakerFetchFn = Callable[[str], Awaitable[dict[str, Any] | None]]
EventsFetchFn = Callable[..., Awaitable[list[PublicEventSummary]]]

_F1_EXCLUDED_MESSAGE = (
    "Formula 1 grandstands are excluded in BucketSeat because each Grand Prix builds unique temporary seating per circuit. "
    "Use a standardized venue instead (NBA, NFL, Concert, Live Theater, Cinema, Flight, or Train)."
)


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
        transport_cache: TtlCache[TransportCabinSpec] | None = None,
        search_cache: TtlCache[PublicEventSearchResult] | None = None,
        live_capture_fn: LiveCaptureFn | None = None,
        alamo_fetch_fn: AlamoFetchFn | None = None,
        list_tabs_fn: ListTabsFn | None = None,
        amtraker_fetch_fn: AmtrakerFetchFn | None = None,
        seatgeek_fetch_fn: EventsFetchFn | None = None,
        ticketmaster_fetch_fn: EventsFetchFn | None = None,
        seat_map_ttl_seconds: float = 90.0,
    ) -> None:
        self.store = store or StateStore()
        self.acl = acl or AccessController()
        self.budget = budget or BudgetLedger(store=self.store)
        self.breaker = breaker or ProviderCircuitBreaker(failure_threshold=3, cooldown_seconds=60.0)
        self.cache = cache or TtlCache(max_entries=256)
        self.transport_cache = transport_cache or TtlCache(max_entries=128)
        self.search_cache = search_cache or TtlCache(max_entries=128)
        self._live_capture = live_capture_fn or capture_live_seat_map
        self._alamo_fetch = alamo_fetch_fn or fetch_alamo_seat_map_api
        self._list_tabs = list_tabs_fn or list_open_cdp_ticketing_tabs
        self._amtraker_fetch = amtraker_fetch_fn or fetch_amtraker_train_status
        self._seatgeek_fetch = seatgeek_fetch_fn or fetch_seatgeek_events
        self._ticketmaster_fetch = ticketmaster_fetch_fn or fetch_ticketmaster_events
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
            if parsed.venue_template == "aircraft":
                src = SourceRef(
                    provider_id="demo",
                    label="Demo MCP",
                    full_name="BucketSeat MCP Demo Fixture",
                    supplied=["aircraft cabin map", "window alignment", "pitch"],
                    tier="seat_map",
                    source_url=parsed.url,
                    price_basis="all_in",
                    transport="demo",
                )
                grid = build_aircraft_seat_map(
                    grid_id=f"demo-{parsed.session_id or 'flight'}",
                    model_code="B737-MAX8",
                    operator="Delta Air Lines",
                    route_label="ATL → AUS",
                    base_price=198.0,
                    source=src,
                )
                title, venue = "ATL → AUS · Delta Air Lines DL 402 (Demo)", "Austin-Bergstrom International (AUS)"
            elif parsed.venue_template == "train":
                src = SourceRef(
                    provider_id="demo",
                    label="Demo MCP",
                    full_name="BucketSeat MCP Demo Fixture",
                    supplied=["railcar seat map", "facing direction", "4-top tables"],
                    tier="seat_map",
                    source_url=parsed.url,
                    price_basis="unknown",
                    transport="demo",
                )
                grid = build_train_seat_map(
                    grid_id=f"demo-{parsed.session_id or 'train'}",
                    model_code="ACELA",
                    operator="Amtrak",
                    route_label="WAS → NYP",
                    base_price=129.0,
                    quiet_car=True,
                    source=src,
                )
                title, venue = "WAS → NYP · Amtrak Acela #2154 (Demo)", "Washington Union Station"
            else:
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

    async def lookup_transport_cabin(
        self,
        carrier: str,
        number: str,
        *,
        date: str | None = None,
        party_size: int = 2,
        user_id: str = "local-dev",
        role_override: Role | None = None,
        allow_live_enrichment: bool = False,
    ) -> TransportCabinSpec:
        """Resolve a flight or Amtrak train carrier + number into a canonical SeatMapGrid + TransportMeta."""
        party = max(1, min(8, int(party_size)))
        combined = f"{carrier} {number}".strip()
        parsed_trip = parse_train_input(combined) or parse_flight_input(combined)

        if parsed_trip is None:
            policy = self.acl.resolve(user_id, role_override=role_override)
            return TransportCabinSpec(
                outcome="denied",
                vehicle_type="aircraft",
                carrier_code=carrier.strip().upper() or "?",
                carrier_name=carrier.strip() or "Unknown carrier",
                trip_number=number.strip(),
                route_label="",
                model_code="UNKNOWN",
                model_name="Unrecognized carrier or trip number",
                departure_date=date,
                booking_url="https://github.com/gilbertanderson/bucketseat-mcp",
                message=f"Could not recognize flight or train '{combined}'. Try examples like DL402, UA1182, BA190, Acela 2154, or NE Regional 172.",
                budget=self.budget.snapshot(policy),
            )

        provider_id: ProviderId = "amtrak_gtfs" if parsed_trip.vehicle_type == "train" else "duffel"
        try:
            policy = self.acl.authorize_inspect(user_id, provider_id, "api_only", role_override=role_override)
        except AccessDeniedError as exc:
            return TransportCabinSpec(
                outcome="denied",
                vehicle_type=parsed_trip.vehicle_type,
                carrier_code=parsed_trip.carrier_code,
                carrier_name=parsed_trip.carrier_name,
                trip_number=parsed_trip.trip_number,
                route_label=parsed_trip.route_label,
                model_code=parsed_trip.model_code,
                model_name=parsed_trip.model_code,
                departure_date=date,
                booking_url="https://github.com/gilbertanderson/bucketseat-mcp",
                message=str(exc),
            )

        cache_key = f"{parsed_trip.vehicle_type}|{parsed_trip.carrier_code}|{parsed_trip.trip_number}|{date or ''}|{party}|{allow_live_enrichment}"
        cached = self.transport_cache.get(cache_key)
        if cached is not None:
            copy = cached.model_copy(deep=True)
            copy.outcome = "cached"
            copy.from_cache = True
            if copy.seat_map is not None:
                copy.seat_map.source.from_cache = True
            copy.budget = self.budget.snapshot(policy)
            return copy

        try:
            self.budget.check_and_reserve(policy, uses_browser=False, estimated_cost_usd=0.0)
        except BudgetExceededError as exc:
            return TransportCabinSpec(
                outcome="denied",
                vehicle_type=parsed_trip.vehicle_type,
                carrier_code=parsed_trip.carrier_code,
                carrier_name=parsed_trip.carrier_name,
                trip_number=parsed_trip.trip_number,
                route_label=parsed_trip.route_label,
                model_code=parsed_trip.model_code,
                model_name=parsed_trip.model_code,
                departure_date=date,
                booking_url="https://github.com/gilbertanderson/bucketseat-mcp",
                message=str(exc),
                budget=self.budget.snapshot(policy),
            )

        route_label = parsed_trip.route_label
        transport_mode = "demo"
        live_note: str | None = None
        if parsed_trip.vehicle_type == "train" and (allow_live_enrichment or live_amtraker_enabled()):
            if not self.breaker.is_open("amtraker"):
                try:
                    live = await retry_async(lambda: self._amtraker_fetch(parsed_trip.trip_number), attempts=2)
                    if live and live.get("routeLabel"):
                        route_label = str(live["routeLabel"])
                        transport_mode = "api"
                        state_txt = live.get("trainState") or "Scheduled"
                        live_note = f"Route enriched via Amtraker v3 ({state_txt})."
                    self.breaker.record_success("amtraker")
                except Exception as exc:
                    self.breaker.record_failure("amtraker", str(exc))
                    live_note = f"Amtraker live enrichment unavailable ({exc}); returned standardized consist layout."

        if parsed_trip.vehicle_type == "aircraft":
            source = SourceRef(
                provider_id="duffel",
                label="Duffel",
                full_name="Duffel Air Seat Maps (Standardized Cabin)",
                supplied=["aircraft cabin map", "seat pitch", "window alignment", "wing/exit rows"],
                tier="seat_map",
                checked_at=utc_now_iso(),
                from_cache=False,
                source_url="https://duffel.com/docs/api/seat-maps",
                price_basis="all_in",
                transport=transport_mode,  # type: ignore[arg-type]
            )
            grid = build_aircraft_seat_map(
                grid_id=f"flt-{parsed_trip.carrier_code.lower()}-{parsed_trip.trip_number}-{parsed_trip.model_code.lower()}",
                model_code=parsed_trip.model_code,  # type: ignore[arg-type]
                operator=parsed_trip.carrier_name,
                route_label=route_label,
                base_price=parsed_trip.base_price,
                source=source,
            )
            booking_url = "https://duffel.com/docs/api/seat-maps"
            msg = live_note or f"Standardized {grid.transport_meta.model_name if grid.transport_meta else parsed_trip.model_code} cabin layout (read-only preview)."
        else:
            source = SourceRef(
                provider_id="amtraker" if transport_mode == "api" else "amtrak_gtfs",
                label="Amtraker" if transport_mode == "api" else "Amtrak GTFS",
                full_name="Amtraker v3 Live Feed" if transport_mode == "api" else "Amtrak Public Schedule GTFS (Standardized Consist)",
                supplied=["railcar seat map", "facing direction", "4-top tables", "window alignment"],
                tier="seat_map",
                checked_at=utc_now_iso(),
                from_cache=False,
                source_url=f"https://api-v3.amtraker.com/v3/trains/{parsed_trip.trip_number}"
                if transport_mode == "api"
                else "https://mobilitydatabase.org/feeds/gtfs/mdb-11",
                price_basis="unknown",
                transport=transport_mode,  # type: ignore[arg-type]
            )
            grid = build_train_seat_map(
                grid_id=f"trn-{parsed_trip.model_code.lower()}-{parsed_trip.trip_number}",
                model_code=parsed_trip.model_code,  # type: ignore[arg-type]
                operator=parsed_trip.carrier_name,
                route_label=route_label,
                base_price=parsed_trip.base_price,
                quiet_car=parsed_trip.quiet_car,
                source=source,
            )
            booking_url = source.source_url or "https://mobilitydatabase.org/feeds/gtfs/mdb-11"
            msg = live_note or f"Standardized {grid.transport_meta.model_name if grid.transport_meta else parsed_trip.model_code} railcar layout (read-only preview)."

        summary = analyze_seat_map(grid, party)
        spec = TransportCabinSpec(
            outcome="ok",
            vehicle_type=parsed_trip.vehicle_type,
            carrier_code=parsed_trip.carrier_code,
            carrier_name=parsed_trip.carrier_name,
            trip_number=parsed_trip.trip_number,
            route_label=route_label,
            model_code=parsed_trip.model_code,
            model_name=grid.transport_meta.model_name if grid.transport_meta else parsed_trip.model_code,
            departure_date=date,
            seat_map=grid,
            seat_summary=summary,
            booking_url=booking_url,
            checked_at=utc_now_iso(),
            from_cache=False,
            message=msg,
            budget=self.budget.snapshot(policy),
        )
        self.transport_cache.set(cache_key, spec, ttl_seconds=self._seat_map_ttl)
        return spec

    async def search_public_events(
        self,
        *,
        query: str = "",
        category: str = "all",
        postal_code: str = "78724",
        date: str | None = None,
        party_size: int = 2,
        user_id: str = "local-dev",
        role_override: Role | None = None,
    ) -> PublicEventSearchResult:
        """Aggregate public listings across offline catalog and optional live SeatGeek/Ticketmaster adapters."""
        norm_cat = category if category in ("all", "movie", "concert", "live_theater", "sports", "flight", "train") else "all"
        policy = self.acl.resolve(user_id, role_override=role_override)

        if is_f1_excluded(query):
            return PublicEventSearchResult(
                outcome="denied",
                query=query,
                category=norm_cat,  # type: ignore[arg-type]
                postal_code=postal_code,
                date=date,
                total=0,
                events=[],
                checked_at=utc_now_iso(),
                from_cache=False,
                message=_F1_EXCLUDED_MESSAGE,
                budget=self.budget.snapshot(policy),
            )

        cache_key = f"{query.strip().lower()}|{norm_cat}|{postal_code.strip()}|{date or ''}|{party_size}"
        cached = self.search_cache.get(cache_key)
        if cached is not None:
            copy = cached.model_copy(deep=True)
            copy.outcome = "cached"
            copy.from_cache = True
            copy.budget = self.budget.snapshot(policy)
            return copy

        try:
            self.budget.check_and_reserve(policy, uses_browser=False, estimated_cost_usd=0.0)
        except BudgetExceededError as exc:
            return PublicEventSearchResult(
                outcome="denied",
                query=query,
                category=norm_cat,  # type: ignore[arg-type]
                postal_code=postal_code,
                date=date,
                total=0,
                events=[],
                message=str(exc),
                budget=self.budget.snapshot(policy),
            )

        events = build_offline_public_events(postal_code=postal_code)
        notes: list[str] = []

        # Merge optional live API results when configured (or injected in tests)
        if norm_cat in ("all", "concert", "live_theater", "sports"):
            if os.getenv("SEATGEEK_CLIENT_ID") or self._seatgeek_fetch is not fetch_seatgeek_events:
                if not self.breaker.is_open("seatgeek"):
                    try:
                        live_sg = await self._seatgeek_fetch(query=query, postal_code=postal_code)
                        if live_sg:
                            events = [*live_sg, *events]
                            notes.append(f"{len(live_sg)} live SeatGeek events")
                        self.breaker.record_success("seatgeek")
                    except Exception as exc:
                        self.breaker.record_failure("seatgeek", str(exc))
            if os.getenv("TICKETMASTER_API_KEY") or self._ticketmaster_fetch is not fetch_ticketmaster_events:
                if not self.breaker.is_open("ticketmaster"):
                    try:
                        live_tm = await self._ticketmaster_fetch(query=query, postal_code=postal_code)
                        if live_tm:
                            events = [*live_tm, *events]
                            notes.append(f"{len(live_tm)} live Ticketmaster events")
                        self.breaker.record_success("ticketmaster")
                    except Exception as exc:
                        self.breaker.record_failure("ticketmaster", str(exc))

        q_low = query.strip().lower()
        filtered: list[PublicEventSummary] = []
        for ev in events:
            if norm_cat != "all" and ev.category != norm_cat:
                continue
            if date and ev.date_key != date:
                continue
            if q_low:
                hay = f"{ev.title} {ev.subtitle or ''} {ev.venue_name} {ev.city} {' '.join(ev.format_tags)}".lower()
                if q_low not in hay:
                    continue
            filtered.append(ev)

        res = PublicEventSearchResult(
            outcome="ok",
            query=query,
            category=norm_cat,  # type: ignore[arg-type]
            postal_code=postal_code,
            date=date,
            total=len(filtered),
            events=filtered,
            checked_at=utc_now_iso(),
            from_cache=False,
            message=f"Includes {', '.join(notes)}." if notes else "Returned deterministic public catalog snapshot (read-only).",
            budget=self.budget.snapshot(policy),
        )
        self.search_cache.set(cache_key, res, ttl_seconds=self._seat_map_ttl)
        return res

    async def resolve_event_or_trip(
        self,
        raw_input: str,
        *,
        party_size: int = 2,
        session_mode: SessionMode = "auto",
        user_id: str = "local-dev",
        role_override: Role | None = None,
        cdp_url: str | None = None,
    ) -> ResolvedTarget:
        """Universal resolver parsing pasted ticketing URLs, flight codes, train numbers, demo URIs, or search queries."""
        clean = raw_input.strip()
        policy = self.acl.resolve(user_id, role_override=role_override)
        if not clean:
            return ResolvedTarget(
                outcome="denied",
                input_kind="unsupported",
                raw_input=raw_input,
                provider_id="demo",
                provider_name="BucketSeat MCP",
                transport="mcp",
                title="Empty input",
                venue_name="",
                message="Provide a ticketing URL, flight number (DL402), train number (Acela 2154), or search query.",
                budget=self.budget.snapshot(policy),
            )

        # 1. Explicit F1 exclusion check (URLs & free text)
        if is_f1_excluded(clean):
            return ResolvedTarget(
                outcome="denied",
                input_kind="unsupported",
                raw_input=clean,
                provider_id="demo",
                provider_name="BucketSeat Policy",
                transport="mcp",
                title="Formula 1 grandstands excluded",
                venue_name="",
                message=_F1_EXCLUDED_MESSAGE,
                budget=self.budget.snapshot(policy),
            )

        # 2. Train numbers (check before flight regex so "Acela 2154" never hits 2-letter airline heuristic)
        train_trip = parse_train_input(clean)
        if train_trip is not None:
            spec = await self.lookup_transport_cabin(
                train_trip.carrier_code,
                train_trip.trip_number,
                party_size=party_size,
                user_id=user_id,
                role_override=role_override,
            )
            return ResolvedTarget(
                outcome=spec.outcome,
                input_kind="train_number",
                raw_input=clean,
                category="train",
                venue_template="train",
                provider_id=spec.seat_map.source.provider_id if spec.seat_map else "amtrak_gtfs",
                provider_name=spec.carrier_name,
                transport=spec.seat_map.source.transport if spec.seat_map else "demo",
                title=f"{spec.route_label} · {spec.carrier_name} #{spec.trip_number}",
                venue_name="Washington Union Station" if "WAS" in spec.route_label else "Austin Amtrak Station",
                booking_url=spec.booking_url,
                carrier_code=spec.carrier_code,
                trip_number=spec.trip_number,
                status=status_from_summary(spec.seat_summary, party_size) if spec.seat_summary else "unverified",
                seat_map=spec.seat_map,
                seat_summary=spec.seat_summary,
                checked_at=spec.checked_at,
                from_cache=spec.from_cache,
                message=spec.message,
                budget=spec.budget,
            )

        # 3. Flight numbers
        flight_trip = parse_flight_input(clean)
        if flight_trip is not None:
            spec = await self.lookup_transport_cabin(
                flight_trip.carrier_code,
                flight_trip.trip_number,
                party_size=party_size,
                user_id=user_id,
                role_override=role_override,
            )
            return ResolvedTarget(
                outcome=spec.outcome,
                input_kind="flight_number",
                raw_input=clean,
                category="flight",
                venue_template="aircraft",
                provider_id="duffel",
                provider_name=spec.carrier_name,
                transport=spec.seat_map.source.transport if spec.seat_map else "demo",
                title=f"{spec.route_label} · {spec.carrier_name} {spec.carrier_code} {spec.trip_number}",
                venue_name=f"{spec.carrier_name} · {spec.model_name}",
                booking_url=spec.booking_url,
                carrier_code=spec.carrier_code,
                trip_number=spec.trip_number,
                status=status_from_summary(spec.seat_summary, party_size) if spec.seat_summary else "unverified",
                seat_map=spec.seat_map,
                seat_summary=spec.seat_summary,
                checked_at=spec.checked_at,
                from_cache=spec.from_cache,
                message=spec.message,
                budget=spec.budget,
            )

        # 4. URLs & demo:// URIs
        looks_like_url = "://" in clean or clean.startswith("file:") or clean.startswith("javascript:")
        if looks_like_url:
            try:
                parsed = parse_ticketing_url(clean)
            except UnsupportedUrlError as exc:
                return ResolvedTarget(
                    outcome="denied",
                    input_kind="unsupported",
                    raw_input=clean,
                    provider_id="demo",
                    provider_name="Unsupported URL",
                    transport="mcp",
                    title="Invalid or unsupported URL",
                    venue_name="",
                    booking_url=None,
                    message=str(exc),
                    budget=self.budget.snapshot(policy),
                )

            input_kind = "demo_uri" if parsed.provider_id == "demo" else "ticketing_url"
            effective_party = parsed.quantity or party_size
            resolved_section = resolve_section_token(parsed.sections, parsed.venue_template)
            sections = section_summaries_for_template(parsed.venue_template)

            should_inspect = (
                parsed.provider_id == "demo"
                or (parsed.provider_id == "alamo" and parsed.cinema_id and parsed.session_id)
                or (session_mode != "api_only" and (policy.allow_playwright or policy.allow_cdp))
            )
            if should_inspect:
                live = await self.inspect_live_seat_map(
                    parsed.url,
                    party_size=effective_party,
                    session_mode=session_mode,
                    user_id=user_id,
                    role_override=role_override,
                    cdp_url=cdp_url,
                )
                title = live.title if (live.outcome in ("ok", "cached") and live.title) else (parsed.event_slug or live.title)
                venue_name = live.venue_name or parsed.provider_name
                if parsed.category == "sports" and parsed.venue_template == "arena" and "spurs" in clean.lower():
                    venue_name = "Frost Bank Center · Caprock 3D Arena"
                return ResolvedTarget(
                    outcome=live.outcome,
                    input_kind=input_kind,
                    raw_input=clean,
                    category=parsed.category,
                    venue_template=parsed.venue_template,
                    provider_id=parsed.provider_id,
                    provider_name=parsed.provider_name,
                    transport=live.transport,
                    title=title,
                    venue_name=venue_name,
                    booking_url=parsed.url,
                    event_id=parsed.event_id,
                    requested_sections=list(parsed.sections),
                    requested_rows=list(parsed.rows),
                    requested_quantity=parsed.quantity,
                    resolved_section=resolved_section,
                    status=live.status,
                    seat_map=live.seat_map,
                    seat_summary=live.seat_summary,
                    best_seat_optics=live.best_seat_optics,
                    section_summaries=sections,
                    checked_at=live.checked_at,
                    from_cache=live.from_cache,
                    message=live.message,
                    budget=live.budget,
                )

            venue_name = (
                "Frost Bank Center · Caprock 3D Arena"
                if (parsed.category == "sports" and "spurs" in clean.lower())
                else parsed.provider_name
            )
            return ResolvedTarget(
                outcome="session_required",
                input_kind=input_kind,
                raw_input=clean,
                category=parsed.category,
                venue_template=parsed.venue_template,
                provider_id=parsed.provider_id,
                provider_name=parsed.provider_name,
                transport="api",
                title=parsed.event_slug or f"{parsed.provider_name} Event",
                venue_name=venue_name,
                booking_url=parsed.url,
                event_id=parsed.event_id,
                requested_sections=list(parsed.sections),
                requested_rows=list(parsed.rows),
                requested_quantity=parsed.quantity,
                resolved_section=resolved_section,
                status="unverified",
                section_summaries=sections,
                checked_at=utc_now_iso(),
                from_cache=False,
                message="Parsed ticketing URL metadata; interactive browser session required for live seat map.",
                budget=self.budget.snapshot(policy),
            )

        # 5. Plain-text search query fallback
        search_res = await self.search_public_events(
            query=clean,
            party_size=party_size,
            user_id=user_id,
            role_override=role_override,
        )
        if search_res.events:
            top = search_res.events[0]
            return ResolvedTarget(
                outcome=search_res.outcome,
                input_kind="search_query",
                raw_input=clean,
                category=top.category,
                venue_template=top.venue_template,
                provider_id=top.provider_id,
                provider_name=top.provider_name,
                transport=top.source.transport,
                title=top.title,
                venue_name=top.venue_name,
                booking_url=top.booking_url,
                status=top.status,
                seat_map=top.seat_map,
                seat_summary=top.seat_summary,
                section_summaries=top.section_summaries,
                checked_at=search_res.checked_at,
                from_cache=search_res.from_cache,
                message=f"Matched top public listing for '{clean}' ({search_res.total} total).",
                budget=search_res.budget,
            )
        return ResolvedTarget(
            outcome="ok",
            input_kind="search_query",
            raw_input=clean,
            provider_id="demo",
            provider_name="BucketSeat Catalog",
            transport="demo",
            title=f"No matches for '{clean}'",
            venue_name="",
            status="unverified",
            checked_at=search_res.checked_at,
            from_cache=search_res.from_cache,
            message="No matching public events found. Try a show title, ticketing URL, flight code (DL402), or train number (Acela 2154).",
            budget=search_res.budget,
        )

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
        for pid, supports_api in (("duffel", True), ("amtrak_gtfs", True), ("amtraker", True)):
            if pid in seen:
                continue
            state, failures, last_err = self.breaker.info(pid)
            items.append(
                ProviderHealthItem(
                    provider_id=pid,  # type: ignore[arg-type]
                    circuit_state=state,
                    failures=failures,
                    last_error=last_err,
                    supports_direct_api=supports_api,
                    supports_browser_session=False,
                )
            )
        return items
