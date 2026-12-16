# BucketSeat MCP Server

A Python **Model Context Protocol (MCP)** server and **FastAPI** bridge that pulls live, real-time seat availability from interactive ticketing platforms (**Alamo Drafthouse**, **Atom Tickets**, **Fandango**, **Ticketmaster**, **StubHub**, **AMC**, **Cinemark**, **SeatGeek**) and normalizes it into [BucketSeat](https://github.com/gilbertanderson/bucketseat)'s canonical `SeatMapGrid` + THX/SMPTE optical telemetry schema.

Built with production AI-engineering patterns:
- **Official MCP Python SDK v2 (`MCPServer`)**: supports `stdio` (Cursor, Claude Desktop, Antigravity) and `streamable-http` transports, exposing **6 tools** and **2 resources**.
- **Strict JSON Schema & Pydantic v2** (`src/bucketseat_mcp/schemas.py`): Draft 2020-12 schemas with camelCase wire aliases matching BucketSeat's TypeScript frontend.
- **Per-User RBAC Access Control** (`src/bucketseat_mcp/access_control.py`): `viewer`, `pro`, and `admin` policies governing provider allowlists, headless Playwright sessions, and Chrome CDP attach.
- **Per-User & Global Budget Limits** (`src/bucketseat_mcp/budget.py`): tracks daily API calls, browser sessions, and estimated USD cost (cache hits cost \$0).
- **Fault Tolerance** (`src/bucketseat_mcp/fault_tolerance.py`): 90s bounded TTL cache, 3-state per-provider circuit breaker (`closed` / `open` / `half_open`), exponential backoff + jitter retries, SSRF host allowlist, and honest CAPTCHA detection (`outcome: "captcha_blocked"` — never attempts to bypass anti-bot walls).
- **Hybrid Live Extraction Engine**:
  1. **Direct JSON API** (`httpx`) for Alamo Drafthouse per-session seat maps.
  2. **Chrome CDP Attach (`connect_over_cdp`)** to reuse your own running Chrome session (`--remote-debugging-port=9222`) on Atom Tickets, Fandango, Ticketmaster, or StubHub.
  3. **Playwright Live Session** intercepting XHR/GraphQL seat-map JSON responses with DOM/ARIA seat-button fallback.

## Quick Start

```bash
uv venv .venv
uv pip install --python .venv/bin/python -e ".[dev]"

# Run full test suite (schemas, RBAC, budgets, circuit breakers, extractors, live MCP ClientSession)
.venv/bin/pytest -v
```

### 1. Run as an MCP Server (`stdio`)

```bash
.venv/bin/bucketseat-mcp --transport stdio
```

Example MCP client config:
```json
{
  "mcpServers": {
    "bucketseat": {
      "command": "/path/to/bucketseat-mcp/.venv/bin/bucketseat-mcp",
      "args": ["--transport", "stdio"],
      "env": {
        "BUCKETSEAT_DEFAULT_ROLE": "admin",
        "BUCKETSEAT_CDP_URL": "http://127.0.0.1:9222"
      }
    }
  }
}
```

### 2. Zero-Infra Meta VR & Meta Glasses Flow (`cloudflared` + Chrome CDP)

Run locally on your laptop with zero cloud accounts or servers:

```bash
# 1. Launch Chrome with remote debugging & open Atom, Fandango, Ticketmaster, or StubHub seat maps
google-chrome --remote-debugging-port=9222

# 2. Start the read-only FastAPI bridge (prints a one-time SHA-256 Admin Token)
BUCKETSEAT_CDP_URL=http://127.0.0.1:9222 .venv/bin/bucketseat-mcp --transport bridge --port 8788

# 3. Expose over free zero-signup HTTPS for Meta Quest / Meta Glasses
cloudflared tunnel --url http://127.0.0.1:8788
```

Open `https://gilbertanderson.com/bucketseat/?mcp=<https://YOUR-TUNNEL.trycloudflare.com>&token=<ADMIN_TOKEN>` on your Meta VR headset or Meta Glasses — BucketSeat auto-saves the bridge connection, strips the token from the address bar, and surfaces **1-tap pills** for your open Atom/Fandango/Alamo/Ticketmaster/StubHub tabs.

## MCP Tools & Resources

| Type | Name | Purpose |
| --- | --- | --- |
| Tool | `inspect_live_seat_map` | Read-only live seat lookup (`SeatMapGrid`, `SeatQualitySummary`, `OpticalMetrics`, `BudgetSnapshot`) |
| Tool | `find_best_seats` | Return top contiguous block for `party_size` with front-row warning & THX/SMPTE optics |
| Tool | `get_seat_optics` | Compute `FOV °`, `neckPitch °`, `offAxis °`, `distance (ft)`, and `thxBand` for a specific seat |
| Tool | `list_active_browser_tabs` | Admin-only: list open Atom, Fandango, Alamo, Ticketmaster & StubHub Chrome tabs (filters out all private tabs) |
| Tool | `get_audit_log` | Query SQLite (`~/.bucketseat-mcp/state.db`) structured audit log (user, provider, transport, latency, cost) |
| Tool | `get_provider_health` | Per-provider circuit-breaker state, failure counts, and live transport matrix |
| Tool | `get_budget_status` | Per-user role, remaining daily API calls, browser session quota, and USD budget |
| Tool | `reset_provider_circuit` | Admin-only circuit-breaker reset + cache flush |
| Resource | `bucketseat://schemas/v1` | Draft 2020-12 JSON Schemas for all canonical payloads |
| Resource | `bucketseat://providers/supported` | Supported ticketing domains and capabilities |
