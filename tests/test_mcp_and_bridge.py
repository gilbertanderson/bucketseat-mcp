"""End-to-end tests for the MCPServer (v2), FastAPI bridge, SHA-256 auth, CDP tab filtering, and SQLite audit/budgets."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from bucketseat_mcp.access_control import TokenAuthenticator
from bucketseat_mcp.http_bridge import create_http_bridge
from bucketseat_mcp.providers.cdp_tabs import OpenTicketingTab, filter_ticketing_tabs
from bucketseat_mcp.providers.demo import build_demo_seat_map
from bucketseat_mcp.providers.live_session import LiveSessionResult
from bucketseat_mcp.server import create_mcp_server
from bucketseat_mcp.service import BucketSeatMcpService
from bucketseat_mcp.storage import StateStore


def test_cdp_tab_filter_excludes_private_and_non_ticketing_tabs() -> None:
    raw = [
        {"id": "1", "type": "page", "title": "Gmail Inbox", "url": "https://mail.google.com/mail/u/0/#inbox"},
        {"id": "2", "type": "page", "title": "My Bank", "url": "https://chase.com/accounts"},
        {"id": "3", "type": "page", "title": "Atom — Dune Seats", "url": "https://www.atomtickets.com/checkout/123"},
        {"id": "4", "type": "page", "title": "Khruangbin — Ticketmaster", "url": "https://www.ticketmaster.com/event/3A001"},
        {"id": "5", "type": "background_page", "title": "Ext", "url": "https://www.fandango.com/"},
    ]
    tabs = filter_ticketing_tabs(raw)
    assert [t.provider_id for t in tabs] == ["atom", "ticketmaster"]


@pytest.mark.asyncio
async def test_mcp_v2_tools_resources_and_sqlite_persistence(tmp_path: Path) -> None:
    db_file = tmp_path / "state.db"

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

    async def fake_tabs(_cdp_url):
        return [
            OpenTicketingTab(
                tab_id="t1",
                title="Dune: Part Three — Atom Tickets",
                url="https://www.atomtickets.com/checkout/dune-789",
                provider_id="atom",
                provider_name="Atom Tickets",
                venue_template="cinema",
            )
        ]

    svc = BucketSeatMcpService(
        store=StateStore(db_file),
        live_capture_fn=fake_live_capture,
        list_tabs_fn=fake_tabs,
    )
    mcp, _ = create_mcp_server(svc)

    tools = await mcp.list_tools()
    tool_names = {t.name for t in tools}
    assert {
        "inspect_live_seat_map",
        "find_best_seats",
        "get_seat_optics",
        "get_provider_health",
        "get_budget_status",
        "list_active_browser_tabs",
        "get_audit_log",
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
        raise AssertionError(f"Unexpected MCP call_tool result: {type(result)}")

    # 1. Inspect Atom URL -> ok + cost charged; second call -> cached at $0 cost
    meta1 = _decode(
        await mcp.call_tool(
            "inspect_live_seat_map",
            {"url": "https://www.atomtickets.com/checkout/dune-789", "party_size": 2, "user_id": "gilbert"},
        )
    )
    assert meta1["outcome"] == "ok"
    assert meta1["providerId"] == "atom"
    first_cost = meta1["budget"]["estimatedCostUsd"]
    assert first_cost > 0

    meta2 = _decode(
        await mcp.call_tool(
            "inspect_live_seat_map",
            {"url": "https://www.atomtickets.com/checkout/dune-789", "party_size": 2, "user_id": "gilbert"},
        )
    )
    assert meta2["outcome"] == "cached"
    assert meta2["budget"]["estimatedCostUsd"] == first_cost

    # 2. Honest CAPTCHA handling
    cap_meta = _decode(
        await mcp.call_tool(
            "inspect_live_seat_map",
            {"url": "https://www.ticketmaster.com/event/captcha123", "party_size": 2, "user_id": "gilbert"},
        )
    )
    assert cap_meta["outcome"] == "captcha_blocked"

    # 3. 1-tap open Chrome CDP ticketing tabs (admin allowed, viewer denied)
    tabs_ok = _decode(await mcp.call_tool("list_active_browser_tabs", {"user_id": "gilbert"}))
    assert tabs_ok["outcome"] == "ok"
    assert tabs_ok["tabs"][0]["providerId"] == "atom"
    tabs_denied = _decode(await mcp.call_tool("list_active_browser_tabs", {"user_id": "demo-viewer"}))
    assert tabs_denied["outcome"] == "denied"

    # 4. Audit log recorded and persists across a fresh SQLite StateStore restart
    audit_before = _decode(await mcp.call_tool("get_audit_log", {"limit": 10, "user_id": "gilbert"}))
    assert len(audit_before["entries"]) >= 3
    svc.store.close()

    restarted_svc = BucketSeatMcpService(store=StateStore(db_file))
    restarted_budget = restarted_svc.budget.snapshot(restarted_svc.acl.resolve("gilbert"))
    assert restarted_budget.calls_used >= 2
    assert len(restarted_svc.get_audit_log(limit=10, user_id="gilbert")["entries"]) >= 3
    restarted_svc.store.close()


@pytest.mark.asyncio
async def test_fastapi_bridge_sha256_auth_tabs_and_audit() -> None:
    async def fake_tabs(_cdp_url):
        return [
            OpenTicketingTab(
                tab_id="t9",
                title="Fandango — IMAX",
                url="https://tickets.fandango.com/MobileExpress/Checkout?tid=XYZ",
                provider_id="fandango",
                provider_name="Fandango",
                venue_template="cinema",
            )
        ]

    svc = BucketSeatMcpService(store=StateStore(":memory:"), list_tabs_fn=fake_tabs)
    auth = TokenAuthenticator(tokens={"secret-admin-tok": ("gilbert", "admin")}, strict=False)
    app = create_http_bridge(svc, auth)
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # Invalid token -> 401
        bad = await client.get("/api/mcp/health", headers={"Authorization": "Bearer wrong-token"})
        assert bad.status_code == 401

        # Unauthenticated falls back to read-only viewer (cannot list admin Chrome tabs)
        anon_tabs = await client.get("/api/mcp/tabs")
        assert anon_tabs.status_code == 200
        assert anon_tabs.json()["outcome"] == "denied"

        # Valid admin Bearer token accesses health, tabs, inspect, and audit
        headers = {"Authorization": "Bearer secret-admin-tok"}
        h = await client.get("/api/mcp/health", headers=headers)
        assert h.status_code == 200
        assert h.json()["caller"]["role"] == "admin"

        t = await client.get("/api/mcp/tabs", headers=headers)
        assert t.status_code == 200
        assert t.json()["outcome"] == "ok"
        assert t.json()["tabs"][0]["providerId"] == "fandango"

        r = await client.post("/api/mcp/inspect", headers=headers, json={"url": "demo://cinema-imax", "partySize": 2})
        assert r.status_code == 200
        assert r.json()["outcome"] == "ok"

        a = await client.get("/api/mcp/audit", headers=headers)
        assert a.status_code == 200
        assert len(a.json()["entries"]) >= 1
