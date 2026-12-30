"""Official Model Context Protocol (MCP) server for BucketSeat built with FastMCP."""

from __future__ import annotations

import json
from typing import Any

from mcp.server.mcpserver import MCPServer

from .access_control import AccessDeniedError
from .providers.url_router import ALLOWED_HOSTS
from .schemas import SessionMode, export_json_schemas
from .scoring import compute_optical_metrics, score_seat_cell
from .service import BucketSeatMcpService


def create_mcp_server(service: BucketSeatMcpService | None = None) -> tuple[MCPServer, BucketSeatMcpService]:
    """Build and configure the BucketSeat MCPServer (MCP SDK v2) with all tools and resources."""
    svc = service or BucketSeatMcpService()
    mcp = MCPServer(
        name="bucketseat-mcp",
        version="0.2.0",
        instructions=(
            "Real-time, reusable seat-availability MCP server for BucketSeat v2 and external apps. "
            "Covers movies, concerts, live theater, sports (NBA/NFL), flights, and trains (excludes F1 grandstands) "
            "via direct JSON APIs, Playwright sessions, and Chrome CDP attach, with RBAC, budgets, circuit breakers, "
            "and honest CAPTCHA reporting."
        ),
    )

    @mcp.tool()
    async def inspect_live_seat_map(
        url: str,
        party_size: int = 2,
        session_mode: SessionMode = "auto",
        user_id: str = "local-dev",
        cdp_url: str | None = None,
    ) -> dict[str, Any]:
        """Fetch and normalize live seat availability for a theater or concert URL into BucketSeat's SeatMapGrid schema."""
        res = await svc.inspect_live_seat_map(
            url,
            party_size=party_size,
            session_mode=session_mode,
            user_id=user_id,
            cdp_url=cdp_url,
        )
        return res.model_dump(by_alias=True, exclude_none=True)

    @mcp.tool()
    async def resolve_event_or_trip(
        input: str,
        party_size: int = 2,
        session_mode: SessionMode = "auto",
        user_id: str = "local-dev",
        cdp_url: str | None = None,
    ) -> dict[str, Any]:
        """Parse pasted StubHub/Ticketmaster/SeatGeek/Alamo URLs, flight numbers (DL402), train numbers (Acela 2154), demo URIs, or queries into a ResolvedTarget."""
        res = await svc.resolve_event_or_trip(
            input,
            party_size=party_size,
            session_mode=session_mode,
            user_id=user_id,
            cdp_url=cdp_url,
        )
        return res.model_dump(by_alias=True, exclude_none=True)

    @mcp.tool()
    async def search_public_events(
        query: str = "",
        category: str = "all",
        postal_code: str = "78724",
        date: str | None = None,
        party_size: int = 2,
        user_id: str = "local-dev",
    ) -> dict[str, Any]:
        """Aggregate public read-only listings across movies, concerts, theater, sports, flights, and trains (F1 excluded)."""
        res = await svc.search_public_events(
            query=query,
            category=category,
            postal_code=postal_code,
            date=date,
            party_size=party_size,
            user_id=user_id,
        )
        return res.model_dump(by_alias=True, exclude_none=True)

    @mcp.tool()
    async def lookup_transport_cabin(
        carrier: str,
        number: str,
        date: str | None = None,
        party_size: int = 2,
        allow_live_enrichment: bool = False,
        user_id: str = "local-dev",
    ) -> dict[str, Any]:
        """Resolve an airline flight or Amtrak train carrier + number into standardized SeatMapGrid + TransportMeta geometry."""
        res = await svc.lookup_transport_cabin(
            carrier,
            number,
            date=date,
            party_size=party_size,
            user_id=user_id,
            allow_live_enrichment=allow_live_enrichment,
        )
        return res.model_dump(by_alias=True, exclude_none=True)

    @mcp.tool()
    async def find_best_seats(
        url: str,
        party_size: int = 2,
        avoid_front_row: bool = True,
        session_mode: SessionMode = "auto",
        user_id: str = "local-dev",
    ) -> dict[str, Any]:
        """Inspect a ticketing URL and return the top-ranked contiguous seat block plus THX/SMPTE optical telemetry."""
        res = await svc.inspect_live_seat_map(
            url,
            party_size=party_size,
            session_mode=session_mode,
            user_id=user_id,
        )
        if res.seat_map is None or res.seat_summary is None:
            return res.model_dump(by_alias=True, exclude_none=True)

        best = res.seat_summary.best_block
        if avoid_front_row and best and best.is_front_row:
            warning = "Only front-row blocks remain open for this party size."
        else:
            warning = None

        return {
            "outcome": res.outcome,
            "providerId": res.provider_id,
            "providerName": res.provider_name,
            "transport": res.transport,
            "title": res.title,
            "venueName": res.venue_name,
            "bookingUrl": res.booking_url,
            "status": res.status,
            "openSeats": res.seat_summary.open_seats,
            "totalSeats": res.seat_summary.total_seats,
            "bestBlock": best.model_dump(by_alias=True) if best else None,
            "bestSeatOptics": res.best_seat_optics.model_dump(by_alias=True) if res.best_seat_optics else None,
            "warning": warning,
            "checkedAt": res.checked_at,
            "fromCache": res.from_cache,
            "budget": res.budget.model_dump(by_alias=True) if res.budget else None,
        }

    @mcp.tool()
    async def get_seat_optics(
        url: str,
        seat_id: str,
        session_mode: SessionMode = "auto",
        user_id: str = "local-dev",
    ) -> dict[str, Any]:
        """Compute exact THX/SMPTE optical viewing geometry (FOV, neck pitch, off-axis, distance) for a specific seat ID."""
        res = await svc.inspect_live_seat_map(url, party_size=1, session_mode=session_mode, user_id=user_id)
        if res.seat_map is None:
            return res.model_dump(by_alias=True, exclude_none=True)

        target = seat_id.strip().upper()
        cell = next((c for c in res.seat_map.cells if c.id.upper() == target), None)
        if cell is None:
            return {
                "outcome": "degraded",
                "message": f"Seat '{seat_id}' was not found on this seat map.",
                "bookingUrl": res.booking_url,
            }
        score, is_front, is_side, reason = score_seat_cell(cell, res.seat_map.rows, res.seat_map.cols)
        optics = compute_optical_metrics(cell, res.seat_map.rows, res.seat_map.cols, res.seat_map.venue_template)
        return {
            "outcome": res.outcome,
            "seatId": cell.id,
            "state": cell.state,
            "kind": cell.kind,
            "price": cell.price,
            "sightlineScore": score,
            "isFrontRow": is_front,
            "isExtremeSide": is_side,
            "reason": reason,
            "optics": optics.model_dump(by_alias=True),
            "source": res.seat_map.source.model_dump(by_alias=True, exclude_none=True),
        }

    @mcp.tool()
    def get_provider_health() -> dict[str, Any]:
        """Return per-provider circuit-breaker state, failure counts, and supported live transports."""
        return {
            "providers": [item.model_dump(by_alias=True) for item in svc.provider_health()],
        }

    @mcp.tool()
    def get_budget_status(user_id: str = "local-dev") -> dict[str, Any]:
        """Inspect a user's RBAC role, remaining daily API calls, browser session quota, and USD budget."""
        policy = svc.acl.resolve(user_id)
        return svc.budget.snapshot(policy).model_dump(by_alias=True)

    @mcp.tool()
    async def list_active_browser_tabs(user_id: str = "local-dev", cdp_url: str | None = None) -> dict[str, Any]:
        """Admin-only: list open Atom, Fandango, Alamo, Ticketmaster, and StubHub Chrome tabs (filters out all private tabs)."""
        return await svc.list_active_browser_tabs(user_id=user_id, cdp_url=cdp_url)

    @mcp.tool()
    def get_audit_log(limit: int = 25, user_id: str = "local-dev") -> dict[str, Any]:
        """Return recent SQLite audit-log entries (admins see all users; non-admins see only their own calls)."""
        return svc.get_audit_log(limit=limit, user_id=user_id)

    @mcp.tool()
    def reset_provider_circuit(provider_id: str | None = None, user_id: str = "local-dev") -> dict[str, Any]:
        """Admin-only tool to reset a tripped provider circuit breaker and clear cached seat maps."""
        try:
            svc.acl.authorize_admin(user_id)
        except AccessDeniedError as exc:
            return {"outcome": "denied", "message": str(exc)}
        svc.breaker.reset(provider_id)
        svc.cache.clear()
        svc.transport_cache.clear()
        svc.search_cache.clear()
        return {
            "outcome": "ok",
            "resetProvider": provider_id or "all",
            "message": f"Circuit breaker reset for {provider_id or 'all providers'} and cache cleared.",
        }

    @mcp.resource("bucketseat://schemas/v1")
    def resource_schemas() -> str:
        """Canonical JSON Schema (Draft 2020-12) definitions for BucketSeat MCP responses (v1 + v2 compatible)."""
        return json.dumps(export_json_schemas(), indent=2)

    @mcp.resource("bucketseat://schemas/v2")
    def resource_schemas_v2() -> str:
        """Canonical JSON Schema (Draft 2020-12) definitions for BucketSeat MCP v2 (transport, sports, resolver)."""
        return json.dumps(export_json_schemas(), indent=2)

    @mcp.resource("bucketseat://providers/supported")
    def resource_supported_providers() -> str:
        """Supported ticketing & transport providers, live capabilities, and explicit scope exclusions."""
        rows = [
            {
                "host": host,
                "providerId": pid,
                "providerName": name,
                "venueTemplate": tpl,
                "directApi": direct_api,
                "playwrightSession": True,
                "chromeCdpAttach": True,
            }
            for host, pid, name, tpl, direct_api in ALLOWED_HOSTS
        ]
        rows.extend(
            [
                {
                    "host": "duffel.com",
                    "providerId": "duffel",
                    "providerName": "Duffel Air Seat Maps",
                    "venueTemplate": "aircraft",
                    "directApi": True,
                    "playwrightSession": False,
                    "chromeCdpAttach": False,
                },
                {
                    "host": "api-v3.amtraker.com",
                    "providerId": "amtraker",
                    "providerName": "Amtraker v3 / Amtrak GTFS",
                    "venueTemplate": "train",
                    "directApi": True,
                    "playwrightSession": False,
                    "chromeCdpAttach": False,
                },
            ]
        )
        return json.dumps({"providers": rows, "excludedCategories": ["f1_grandstands"]}, indent=2)

    return mcp, svc
