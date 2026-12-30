"""Unit & integration tests for BucketSeat MCP v0.2.0 resolver, transport cabins, public search, and HTTP bridge."""

from __future__ import annotations

import json

import httpx
import pytest
import respx

from bucketseat_mcp.access_control import TokenAuthenticator
from bucketseat_mcp.http_bridge import create_http_bridge
from bucketseat_mcp.providers.live_session import LiveSessionResult
from bucketseat_mcp.providers.public_events import fetch_seatgeek_events, fetch_ticketmaster_events, resolve_section_token
from bucketseat_mcp.providers.transport import fetch_amtraker_train_status, parse_flight_input, parse_train_input
from bucketseat_mcp.providers.url_router import UnsupportedUrlError, is_f1_excluded, parse_ticketing_url
from bucketseat_mcp.schemas import export_json_schemas
from bucketseat_mcp.server import create_mcp_server
from bucketseat_mcp.service import BucketSeatMcpService
from bucketseat_mcp.storage import StateStore


def test_v2_json_schemas_export_camel_case_aliases() -> None:
    schemas = export_json_schemas()
    for name in (
        "TransportMeta",
        "TransportCabinSpec",
        "SectionOfferSummary",
        "PublicEventSummary",
        "PublicEventSearchResult",
        "ResolvedTarget",
    ):
        assert name in schemas

    assert "vehicleType" in schemas["TransportMeta"]["properties"]
    assert "wingRowRange" in schemas["TransportMeta"]["properties"]
    assert "minPrice" in schemas["SectionOfferSummary"]["properties"]
    assert "resolvedSection" in schemas["ResolvedTarget"]["properties"]
    assert "inputKind" in schemas["ResolvedTarget"]["properties"]
    assert "seatMap" in schemas["TransportCabinSpec"]["properties"]


def test_url_router_extracts_stubhub_spurs_sections_and_excludes_f1() -> None:
    spurs_url = (
        "https://www.stubhub.com/san-antonio-spurs-san-antonio-tickets-12-27-2026/"
        "event/161713862/?backUrl=%2Fsan-antonio-spurs-tickets%2Fperformer%2F3042"
        "&lt=29.4246002&lg=-98.4951405&quantity=2&sections=149077&ticketClasses=329&rows="
    )
    parsed = parse_ticketing_url(spurs_url)
    assert parsed.provider_id == "stubhub"
    assert parsed.category == "sports"
    assert parsed.venue_template == "arena"
    assert parsed.event_id == "161713862"
    assert parsed.quantity == 2
    assert parsed.sections == ("149077",)
    assert parsed.ticket_classes == ("329",)
    assert resolve_section_token(parsed.sections, parsed.venue_template) == "207"

    tm = parse_ticketing_url("https://www.ticketmaster.com/austin-symphony-holiday-pops/event/TM12345?section=105&row=4")
    assert tm.category == "live_theater"
    assert tm.venue_template == "hall"
    assert tm.sections == ("105",)
    assert tm.rows == ("4",)

    sg = parse_ticketing_url("https://seatgeek.com/cowboys-football-tickets/12345678?qty=4")
    assert sg.provider_id == "seatgeek"
    assert sg.category == "sports"
    assert sg.venue_template == "stadium"
    assert sg.quantity == 4

    assert parse_ticketing_url("demo://flight").venue_template == "aircraft"
    assert parse_ticketing_url("demo://train").venue_template == "train"
    assert parse_ticketing_url("demo://sports").category == "sports"

    assert is_f1_excluded("F1 Austin Grand Prix tickets") is True
    assert is_f1_excluded("https://www.stubhub.com/formula-1-grand-prix-tickets/event/999/") is True
    assert is_f1_excluded("San Antonio Spurs vs Atlanta Hawks") is False

    with pytest.raises(UnsupportedUrlError):
        parse_ticketing_url("http://10.0.0.1/internal")


def test_transport_parsers_cover_flights_and_trains() -> None:
    dl = parse_flight_input("DL402")
    assert dl is not None and dl.carrier_code == "DL" and dl.trip_number == "402" and dl.model_code == "B737-MAX8"
    ua = parse_flight_input("UA 1182")
    assert ua is not None and ua.carrier_code == "UA" and ua.model_code == "A321neo"
    ba = parse_flight_input("BA190")
    assert ba is not None and ba.model_code == "B787-9"
    b6 = parse_flight_input("B6 418")
    assert b6 is not None and b6.carrier_code == "B6" and b6.model_code == "A321neo"
    aa = parse_flight_input("AA3510")
    assert aa is not None and aa.model_code == "E175"

    acela = parse_train_input("Acela 2154")
    assert acela is not None and acela.model_code == "ACELA" and acela.quiet_car is True
    reg = parse_train_input("NE Regional 172")
    assert reg is not None and reg.model_code == "REGIONAL" and reg.trip_number == "172"
    eagle = parse_train_input("Texas Eagle 22")
    assert eagle is not None and eagle.model_code == "SUPERLINER"


@pytest.mark.asyncio
@respx.mock
async def test_lookup_transport_cabin_caching_and_amtraker_mock() -> None:
    route = respx.get("https://api-v3.amtraker.com/v3/trains/2154").mock(
        return_value=httpx.Response(
            200,
            json={"2154": [{"origCode": "WAS", "destCode": "BOS", "trainState": "Active", "routeName": "Acela", "heading": "N"}]},
        )
    )
    amtraker_info = await fetch_amtraker_train_status("2154")
    assert route.called
    assert amtraker_info is not None and amtraker_info["routeLabel"] == "WAS → BOS"

    async def fake_amtraker(num: str):
        return {"routeLabel": "WAS → BOS", "trainState": "Active", "checkedAt": "2026-12-30T00:00:00Z"}

    svc = BucketSeatMcpService(store=StateStore(":memory:"), amtraker_fetch_fn=fake_amtraker)
    fl1 = await svc.lookup_transport_cabin("DL", "402", party_size=2, user_id="demo-viewer")
    assert fl1.outcome == "ok"
    assert fl1.model_code == "B737-MAX8"
    assert fl1.seat_map is not None and fl1.seat_map.transport_meta is not None
    assert fl1.seat_map.transport_meta.vehicle_type == "aircraft"

    fl2 = await svc.lookup_transport_cabin("DL", "402", party_size=2, user_id="demo-viewer")
    assert fl2.outcome == "cached"
    assert fl2.from_cache is True
    assert fl2.budget is not None and fl2.budget.estimated_cost_usd == 0.0

    tr = await svc.lookup_transport_cabin("Acela", "2154", party_size=2, user_id="gilbert", allow_live_enrichment=True)
    assert tr.outcome == "ok"
    assert tr.route_label == "WAS → BOS"
    assert tr.seat_map is not None and tr.seat_map.venue_template == "train"
    assert tr.seat_map.transport_meta is not None and tr.seat_map.transport_meta.table_row_pairs == [(3, 4), (7, 8)]
    svc.store.close()


@pytest.mark.asyncio
@respx.mock
async def test_search_public_events_offline_mocked_apis_and_f1_exclusion() -> None:
    respx.get("https://api.seatgeek.com/2/events").mock(
        return_value=httpx.Response(
            200,
            json={
                "events": [
                    {
                        "id": 42,
                        "short_title": "Austin FC vs LAFC",
                        "type": "mls",
                        "datetime_local": "2026-12-20T19:00:00",
                        "url": "https://seatgeek.com/austin-fc-tickets/42",
                        "venue": {"name": "Q2 Stadium", "city": "Austin", "state": "TX", "postal_code": "78758"},
                        "stats": {"listing_count": 88, "lowest_price": 55, "highest_price": 240},
                    }
                ]
            },
        )
    )
    respx.get("https://app.ticketmaster.com/discovery/v2/events.json").mock(
        return_value=httpx.Response(
            200,
            json={
                "_embedded": {
                    "events": [
                        {
                            "id": "TM99",
                            "name": "Spurs vs Nuggets",
                            "url": "https://www.ticketmaster.com/spurs-vs-nuggets/event/TM99",
                            "dates": {"start": {"localDate": "2026-12-22", "localTime": "19:30:00"}},
                            "classifications": [{"segment": {"name": "Sports"}}],
                            "priceRanges": [{"min": 79, "max": 410}],
                            "_embedded": {"venues": [{"name": "Frost Bank Center", "city": {"name": "San Antonio"}, "state": {"stateCode": "TX"}}]},
                        }
                    ]
                }
            },
        )
    )

    sg = await fetch_seatgeek_events(query="Austin", client_id="test-sg")
    assert len(sg) == 1 and sg[0].category == "sports" and sg[0].venue_template == "stadium"
    tm = await fetch_ticketmaster_events(query="Spurs", api_key="test-tm")
    assert len(tm) == 1 and tm[0].category == "sports" and tm[0].venue_template == "arena"

    svc = BucketSeatMcpService(
        store=StateStore(":memory:"),
        seatgeek_fetch_fn=lambda query="", postal_code="78724": fetch_seatgeek_events(query=query, postal_code=postal_code, client_id="test-sg"),
        ticketmaster_fetch_fn=lambda query="", postal_code="78724": fetch_ticketmaster_events(query=query, postal_code=postal_code, api_key="test-tm"),
    )
    res = await svc.search_public_events(query="Spurs", category="sports", postal_code="78724")
    assert res.outcome == "ok"
    assert res.total >= 2
    assert any(ev.id == "tm-TM99" for ev in res.events)

    f1 = await svc.search_public_events(query="F1 Austin Grand Prix", category="sports")
    assert f1.outcome == "denied"
    assert f1.total == 0
    assert "temporary seating" in (f1.message or "").lower()
    svc.store.close()


@pytest.mark.asyncio
async def test_resolve_event_or_trip_preserves_section_on_captcha_blocked() -> None:
    async def captcha_capture(parsed, *, use_cdp=False, cdp_url=None):
        return LiveSessionResult(
            grid=None,
            title="Verify you are human",
            venue_name=parsed.provider_name,
            transport="playwright_session",
            bot_gate_reason="CAPTCHA detected; open booking URL directly.",
        )

    svc = BucketSeatMcpService(store=StateStore(":memory:"), live_capture_fn=captcha_capture)
    spurs_url = "https://www.stubhub.com/san-antonio-spurs-san-antonio-tickets-12-27-2026/event/161713862/?quantity=2&sections=149077&ticketClasses=329"
    resolved = await svc.resolve_event_or_trip(spurs_url, user_id="gilbert")
    assert resolved.outcome == "captcha_blocked"
    assert resolved.input_kind == "ticketing_url"
    assert resolved.category == "sports"
    assert resolved.venue_template == "arena"
    assert resolved.resolved_section == "207"
    assert resolved.requested_quantity == 2
    assert len(resolved.section_summaries) >= 3
    assert any(s.section == "207" and s.min_price == 178 for s in resolved.section_summaries)

    f1_res = await svc.resolve_event_or_trip("F1 Grand Prix Austin tickets")
    assert f1_res.outcome == "denied"
    assert f1_res.input_kind == "unsupported"
    svc.store.close()


@pytest.mark.asyncio
async def test_v2_mcp_tools_resources_and_http_bridge_openapi() -> None:
    async def captcha_capture(parsed, *, use_cdp=False, cdp_url=None):
        return LiveSessionResult(
            grid=None,
            title="Bot gate",
            venue_name=parsed.provider_name,
            transport="playwright_session",
            bot_gate_reason="CAPTCHA gate hit.",
        )

    svc = BucketSeatMcpService(store=StateStore(":memory:"), live_capture_fn=captcha_capture)
    mcp, _ = create_mcp_server(svc)

    tool_names = {t.name for t in await mcp.list_tools()}
    assert {
        "inspect_live_seat_map",
        "resolve_event_or_trip",
        "search_public_events",
        "lookup_transport_cabin",
        "find_best_seats",
        "get_seat_optics",
        "list_active_browser_tabs",
        "get_audit_log",
        "get_provider_health",
        "get_budget_status",
        "reset_provider_circuit",
    }.issubset(tool_names)

    resource_uris = {str(r.uri) for r in await mcp.list_resources()}
    assert {"bucketseat://schemas/v1", "bucketseat://schemas/v2", "bucketseat://providers/supported"}.issubset(resource_uris)

    sup_res = await mcp.read_resource("bucketseat://providers/supported")
    sup_text = sup_res.contents[0].text if hasattr(sup_res, "contents") else sup_res[0].content
    sup_payload = json.loads(sup_text)
    assert "f1_grandstands" in sup_payload["excludedCategories"]

    def _decode(result) -> dict:
        if hasattr(result, "structuredContent") and result.structuredContent:
            return dict(result.structuredContent)
        if hasattr(result, "content") and result.content:
            return json.loads(result.content[0].text)
        if isinstance(result, tuple) and len(result) == 2 and isinstance(result[1], dict):
            return result[1]
        if isinstance(result, list) and result:
            return json.loads(result[0].text)
        raise AssertionError(f"Unexpected MCP call_tool result: {type(result)} {result!r}")

    dl_res = _decode(await mcp.call_tool("resolve_event_or_trip", {"input": "DL402"}))
    assert dl_res["inputKind"] == "flight_number"
    assert dl_res["venueTemplate"] == "aircraft"

    acela_res = _decode(await mcp.call_tool("lookup_transport_cabin", {"carrier": "Acela", "number": "2154"}))
    assert acela_res["modelCode"] == "ACELA"

    auth = TokenAuthenticator(tokens={"secret-token-123": ("gilbert", "admin")}, strict=False)
    app = create_http_bridge(svc, auth)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # Invalid Bearer token -> 401
        bad = await client.get("/api/mcp/health", headers={"Authorization": "Bearer wrong-token"})
        assert bad.status_code == 401

        # Anonymous read-only viewer allowed on v2 resolve, search, and transport endpoints
        r_res = await client.post("/api/mcp/resolve", json={"input": "Acela 2154", "partySize": 2})
        assert r_res.status_code == 200
        assert r_res.json()["inputKind"] == "train_number"

        s_res = await client.get("/api/mcp/search", params={"category": "sports", "query": "Spurs"})
        assert s_res.status_code == 200
        assert s_res.json()["total"] >= 1

        t_res = await client.get("/api/mcp/transport", params={"carrier": "DL", "number": "402"})
        assert t_res.status_code == 200
        assert t_res.json()["modelCode"] == "B737-MAX8"

        # Valid SHA-256 admin Bearer token accesses health (0.2.0) and tabs
        headers = {"Authorization": "Bearer secret-token-123"}
        h = await client.get("/api/mcp/health", headers=headers)
        assert h.status_code == 200
        assert h.json()["version"] == "0.2.0"
        assert h.json()["caller"]["role"] == "admin"
        assert "f1_grandstands" in h.json()["excludedCategories"]

        openapi = await client.get("/openapi.json")
        assert openapi.status_code == 200
        paths = openapi.json()["paths"]
        for p in (
            "/api/mcp/health",
            "/api/mcp/budget",
            "/api/mcp/tabs",
            "/api/mcp/audit",
            "/api/mcp/schemas",
            "/api/mcp/inspect",
            "/api/mcp/resolve",
            "/api/mcp/search",
            "/api/mcp/transport",
        ):
            assert p in paths
    svc.store.close()
