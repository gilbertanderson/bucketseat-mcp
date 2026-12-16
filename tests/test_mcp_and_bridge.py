"""End-to-end tests for the FastMCP protocol server and the FastAPI HTTP bridge."""

from __future__ import annotations

import json

import httpx
import pytest

from bucketseat_mcp.http_bridge import create_http_bridge
from bucketseat_mcp.providers.demo import build_demo_seat_map
from bucketseat_mcp.providers.live_session import LiveSessionResult
from bucketseat_mcp.server import create_mcp_server
from bucketseat_mcp.service import BucketSeatMcpService


@pytest.mark.asyncio
async def test_fastmcp_tools_and_resources_end_to_end() -> None:
    async def fake_live_capture(parsed, *, use_cdp=False, cdp_url=None):
        if "captcha" in parsed.url:
            return LiveSessionResult(
                grid=None,
                title="Verify you are human",
                venue_name=parsed.provider_name,
                transport="chrome_cdp" if use_cdp else "playwright_session",
                bot_gate_reason="CAPTCHA detected; open booking URL directly.",
            )
        title, venue, grid = build_demo_seat_map("atom-live", parsed.venue_template)
        grid.source.provider_id = parsed.provider_id
        grid.source.transport = "chrome_cdp" if use_cdp else "playwright_session"
        return LiveSessionResult(
            grid=grid,
            title=title,
            venue_name=venue,
            transport=grid.source.transport,
            note="Captured via mocked live session.",
        )

    svc = BucketSeatMcpService(live_capture_fn=fake_live_capture)
    mcp, _ = create_mcp_server(svc)

    # Verify all 6 MCP tools & 2 resources are registered
    tools = await mcp.list_tools()
    tool_names = {t.name for t in tools}
    assert {
        "inspect_live_seat_map",
        "find_best_seats",
        "get_seat_optics",
        "get_provider_health",
        "get_budget_status",
        "reset_provider_circuit",
    }.issubset(tool_names)

    resources = await mcp.list_resources()
    resource_uris = {str(r.uri) for r in resources}
    assert "bucketseat://schemas/v1" in resource_uris
    assert "bucketseat://providers/supported" in resource_uris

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

    # 1. Call inspect_live_seat_map on an Atom Tickets URL (first call = ok, second = cached at $0 cost)
    meta1 = _decode(
        await mcp.call_tool(
            "inspect_live_seat_map",
            {"url": "https://www.atomtickets.com/checkout/dune-789", "party_size": 2, "user_id": "gilbert"},
        )
    )
    assert meta1["outcome"] == "ok"
    assert meta1["providerId"] == "atom"
    assert meta1["seatMap"]["rows"] == 8
    assert meta1["bestSeatOptics"]["thxBand"] in ("Optimal", "Good")
    first_cost = meta1["budget"]["estimatedCostUsd"]
    assert first_cost > 0

    meta2 = _decode(
        await mcp.call_tool(
            "inspect_live_seat_map",
            {"url": "https://www.atomtickets.com/checkout/dune-789", "party_size": 2, "user_id": "gilbert"},
        )
    )
    assert meta2["outcome"] == "cached"
    assert meta2["fromCache"] is True
    assert meta2["budget"]["estimatedCostUsd"] == first_cost  # Cache hit costs $0

    # 2. Honest CAPTCHA handling
    cap_meta = _decode(
        await mcp.call_tool(
            "inspect_live_seat_map",
            {"url": "https://www.ticketmaster.com/event/captcha123", "party_size": 2, "user_id": "gilbert"},
        )
    )
    assert cap_meta["outcome"] == "captcha_blocked"
    assert "CAPTCHA" in cap_meta["message"]

    # 3. RBAC blocks demo-viewer from admin reset_provider_circuit
    denied_meta = _decode(await mcp.call_tool("reset_provider_circuit", {"provider_id": "atom", "user_id": "demo-viewer"}))
    assert denied_meta["outcome"] == "denied"

    # 4. get_seat_optics returns real geometric telemetry
    opt_meta = _decode(await mcp.call_tool("get_seat_optics", {"url": "demo://cinema", "seat_id": "F-6", "user_id": "gilbert"}))
    assert opt_meta["seatId"] == "F-6"
    assert opt_meta["optics"]["screenFovDeg"] > 0

    # 5. Read JSON Schema resource
    schema_res = await mcp.read_resource("bucketseat://schemas/v1")
    schema_text = schema_res.contents[0].text if hasattr(schema_res, "contents") else schema_res[0].content
    schema_payload = json.loads(schema_text)
    assert "SeatMapGrid" in schema_payload


@pytest.mark.asyncio
async def test_fastapi_http_bridge_endpoints() -> None:
    svc = BucketSeatMcpService()
    app = create_http_bridge(svc)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        h = await client.get("/api/mcp/health")
        assert h.status_code == 200
        assert h.json()["ok"] is True

        b = await client.get("/api/mcp/budget", params={"user_id": "gilbert"})
        assert b.status_code == 200
        assert b.json()["role"] == "admin"

        r = await client.post("/api/mcp/inspect", json={"url": "demo://cinema-imax", "partySize": 2, "userId": "gilbert"})
        assert r.status_code == 200
        body = r.json()
        assert body["outcome"] == "ok"
        assert body["seatMap"]["rows"] == 8
        assert body["seatSummary"]["bestBlock"] is not None
