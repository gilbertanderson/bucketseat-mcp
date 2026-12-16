"""Unit tests for schemas, sightline optics, RBAC ACL, budget limits, circuit breaker, and extractors."""

from __future__ import annotations

import pytest

from bucketseat_mcp.access_control import AccessController, AccessDeniedError
from bucketseat_mcp.budget import COST_API_CALL_USD, COST_PLAYWRIGHT_SESSION_USD, BudgetExceededError, BudgetLedger
from bucketseat_mcp.fault_tolerance import ProviderCircuitBreaker, TtlCache, retry_async
from bucketseat_mcp.providers.alamo import parse_alamo_seat_map
from bucketseat_mcp.providers.browser_extractors import (
    DomSeatDescriptor,
    detect_bot_gate,
    extract_seat_map_from_dom_seats,
    extract_seat_map_from_json,
)
from bucketseat_mcp.providers.demo import build_demo_seat_map
from bucketseat_mcp.providers.url_router import UnsupportedUrlError, parse_ticketing_url
from bucketseat_mcp.schemas import SourceRef, export_json_schemas
from bucketseat_mcp.scoring import analyze_seat_map, compute_optical_metrics, status_from_summary


def test_json_schema_export_uses_camel_case_wire_aliases() -> None:
    schemas = export_json_schemas()
    assert "LiveSeatMapResponse" in schemas
    props = schemas["LiveSeatMapResponse"]["properties"]
    assert "providerId" in props
    assert "seatMap" in props
    assert "bestSeatOptics" in props


def test_optical_telemetry_and_scoring_distinguish_optimal_vs_front_row() -> None:
    _, _, grid = build_demo_seat_map("cinema-optics", "cinema")
    summary = analyze_seat_map(grid, party_size=2)
    assert summary.open_seats > 0
    assert summary.best_block is not None
    assert status_from_summary(summary, 2) in ("plenty", "limited")

    front = next(c for c in grid.cells if c.row_index == 0 and c.col_index == 5)
    mid = next(c for c in grid.cells if c.row_index == 5 and c.col_index == 6)
    front_opt = compute_optical_metrics(front, grid.rows, grid.cols, "cinema")
    mid_opt = compute_optical_metrics(mid, grid.rows, grid.cols, "cinema")
    assert front_opt.thx_band == "Close"
    assert mid_opt.thx_band == "Optimal"
    assert front_opt.neck_pitch_deg > mid_opt.neck_pitch_deg


def test_url_router_parses_all_supported_platforms_and_blocks_ssrf() -> None:
    alamo = parse_ticketing_url("https://drafthouse.com/austin/show/dune?cinemaId=0004&sessionId=998877")
    assert alamo.provider_id == "alamo"
    assert alamo.cinema_id == "0004"
    assert alamo.session_id == "998877"

    atom = parse_ticketing_url("https://www.atomtickets.com/checkout/123456")
    assert atom.provider_id == "atom"

    fandango = parse_ticketing_url("https://tickets.fandango.com/MobileExpress/Checkout?tid=AABB")
    assert fandango.provider_id == "fandango"

    tm = parse_ticketing_url("https://www.ticketmaster.com/khruangbin-austin/event/3A0061234567")
    assert tm.provider_id == "ticketmaster"
    assert tm.event_id == "3A0061234567"

    sh = parse_ticketing_url("https://www.stubhub.com/khruangbin-tickets/event/153982341/")
    assert sh.provider_id == "stubhub"
    assert sh.event_id == "153982341"

    for bad in ("file:///etc/passwd", "http://127.0.0.1:8080/secret", "http://169.254.169.254/latest", "https://evil.example.com/seats"):
        with pytest.raises(UnsupportedUrlError):
            parse_ticketing_url(bad)


def test_rbac_access_control_enforces_viewer_pro_admin_boundaries() -> None:
    acl = AccessController()
    # Viewer cannot query Atom or launch Playwright/CDP
    with pytest.raises(AccessDeniedError):
        acl.authorize_inspect("demo-viewer", "atom", "auto")
    with pytest.raises(AccessDeniedError):
        acl.authorize_inspect("demo-viewer", "alamo", "playwright")
    # Pro can use Playwright on Atom/Fandango, but cannot attach to admin Chrome CDP
    pro_pol = acl.authorize_inspect("pro-user", "atom", "playwright")
    assert pro_pol.role == "pro"
    with pytest.raises(AccessDeniedError):
        acl.authorize_inspect("pro-user", "atom", "cdp")
    # Admin can use Chrome CDP
    admin_pol = acl.authorize_inspect("gilbert", "atom", "cdp")
    assert admin_pol.allow_cdp is True


def test_budget_ledger_enforces_user_limits() -> None:
    acl = AccessController()
    viewer = acl.resolve("demo-viewer")
    ledger = BudgetLedger(global_daily_usd_limit=5.0)
    # Viewer has 0 browser sessions allowed
    with pytest.raises(BudgetExceededError):
        ledger.check_and_reserve(viewer, uses_browser=True, estimated_cost_usd=COST_PLAYWRIGHT_SESSION_USD)
    # Direct API calls succeed within budget
    ledger.check_and_reserve(viewer, uses_browser=False, estimated_cost_usd=COST_API_CALL_USD)
    snap = ledger.snapshot(viewer)
    assert snap.calls_used == 1
    assert snap.estimated_cost_usd == pytest.approx(COST_API_CALL_USD)


@pytest.mark.asyncio
async def test_circuit_breaker_and_retry_async() -> None:
    breaker = ProviderCircuitBreaker(failure_threshold=2, cooldown_seconds=0.05)
    assert breaker.state("atom") == "closed"
    breaker.record_failure("atom", "timeout")
    assert breaker.state("atom") == "closed"
    breaker.record_failure("atom", "timeout")
    assert breaker.is_open("atom") is True

    calls = 0

    async def flaky() -> str:
        nonlocal calls
        calls += 1
        if calls < 2:
            raise RuntimeError("transient")
        return "ok"

    assert await retry_async(flaky, attempts=3, base_delay_seconds=0.01) == "ok"
    assert calls == 2

    cache: TtlCache[str] = TtlCache(max_entries=2)
    cache.set("k1", "v1", ttl_seconds=60)
    assert cache.get("k1") == "v1"


def test_extractors_normalize_alamo_atom_stubhub_dom_and_detect_captcha() -> None:
    src = SourceRef(provider_id="atom", label="Atom", full_name="Atom Tickets", supplied=["live seat map"], tier="seat_map")

    # 1. Alamo JSON
    alamo_payload = {
        "data": {
            "seatingData": {
                "areas": [
                    {
                        "rows": [
                            {
                                "physicalName": "E",
                                "seats": [
                                    {"columnIndex": 0, "seatStatus": "EMPTY", "seatStyle": "NORMAL", "priceInCents": 1850},
                                    {"columnIndex": 1, "seatStatus": "EMPTY", "seatStyle": "NORMAL", "priceInCents": 1850},
                                    {"columnIndex": 3, "seatStatus": "SOLD", "seatStyle": "NORMAL", "priceInCents": 1850},
                                ],
                            }
                        ]
                    }
                ]
            }
        }
    }
    alamo_grid = parse_alamo_seat_map("s1", alamo_payload, src)
    assert alamo_grid is not None
    assert alamo_grid.rows == 1 and alamo_grid.cols == 4
    assert any(c.state == "aisle" for c in alamo_grid.cells)

    # 2. Atom / Fandango XHR JSON
    atom_payload = {
        "seatMap": {
            "rows": [
                {
                    "rowLabel": "F",
                    "seats": [
                        {"seatNumber": "1", "available": True, "type": "recliner", "price": 19.5},
                        {"seatNumber": "2", "available": True, "type": "recliner", "price": 19.5},
                        {"seatNumber": "3", "available": False, "type": "recliner", "price": 19.5},
                    ],
                }
            ]
        }
    }
    atom_grid = extract_seat_map_from_json(atom_payload, provider_id="atom", source=src)
    assert atom_grid is not None
    assert sum(1 for c in atom_grid.cells if c.state == "open") == 2

    # 3. StubHub listings JSON
    sh_payload = {
        "listings": [
            {"section": "102", "row": "A", "quantity": 4, "price": 145},
            {"section": "102", "row": "C", "quantity": 2, "price": 120},
        ]
    }
    sh_grid = extract_seat_map_from_json(sh_payload, provider_id="stubhub", source=src, venue_template="arena")
    assert sh_grid is not None
    assert sh_grid.venue_template == "arena"

    # 4. DOM ARIA seat buttons
    dom_grid = extract_seat_map_from_dom_seats(
        [
            DomSeatDescriptor(label="Row D Seat 1 Available"),
            DomSeatDescriptor(label="Row D Seat 2 Available"),
            DomSeatDescriptor(label="Row D Seat 3 Sold", disabled=True),
            DomSeatDescriptor(label="Row E Seat 1 Available"),
            DomSeatDescriptor(label="Row E Seat 2 Available"),
        ],
        provider_id="fandango",
        source=src,
    )
    assert dom_grid is not None
    assert dom_grid.rows == 2

    # 5. Honest CAPTCHA detection
    assert detect_bot_gate(403, "Access Denied", "") is not None
    assert detect_bot_gate(200, "Verify you are human", "cf-turnstile challenge") is not None
    assert detect_bot_gate(200, "Atom Tickets — Select Seats", "Row F Seat 7 Available") is None
