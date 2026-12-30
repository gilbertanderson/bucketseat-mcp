# BucketSeat MCP Server

A Python **Model Context Protocol (MCP)** server and **FastAPI** bridge that pulls live, real-time seat availability from interactive ticketing platforms (**Alamo Drafthouse**, **Atom Tickets**, **Fandango**, **Ticketmaster**, **StubHub**, **AMC**, **Cinemark**, **SeatGeek**) and normalizes it into [BucketSeat](https://github.com/gilbertanderson/bucketseat)'s canonical `SeatMapGrid` + THX/SMPTE optical telemetry schema.

Built with production AI-engineering patterns:
- **Official MCP Python SDK v2 (`MCPServer`)**: supports `stdio` (Cursor, Claude Desktop, Antigravity) and `streamable-http` transports, exposing **11 tools** and **3 resources**.
- **Strict JSON Schema & Pydantic v2** (`src/bucketseat_mcp/schemas.py`): Draft 2020-12 v1 + v2 schemas with camelCase wire aliases matching BucketSeat's TypeScript frontend (`ResolvedTarget`, `TransportCabinSpec`, `SectionOfferSummary`, `PublicEventSearchResult`).
- **Reusable Across Apps**: covers **Movies**, **Concerts**, **Live Theater**, **Sports (NBA / NFL)**, **Flights (`A321neo`, `787-9`, `737 MAX 8`, `E175`)**, and **Trains (`Acela`, `NE Regional`, `Superliner`)**. **Explicitly excludes F1 grandstands** because each Grand Prix builds unique temporary seating per circuit.
- **Per-User RBAC & SHA-256 Bearer Auth** (`src/bucketseat_mcp/access_control.py`): `viewer`, `pro`, and `admin` policies governing provider allowlists, headless Playwright sessions, Chrome CDP attach, and hashed API keys (`BUCKETSEAT_API_KEYS` or auto-generated one-time admin token).
- **Persistent SQLite Budget & Audit Store** (`src/bucketseat_mcp/storage.py`, `src/bucketseat_mcp/budget.py`): tracks daily API calls, browser sessions, estimated USD cost (cache hits cost \$0), and structured audit logs (`~/.bucketseat-mcp/state.db`).
- **Fault Tolerance** (`src/bucketseat_mcp/fault_tolerance.py`): 90s bounded TTL cache, 3-state per-provider circuit breaker (`closed` / `open` / `half_open`), exponential backoff + jitter retries, SSRF host allowlist, and honest CAPTCHA detection (`outcome: "captcha_blocked"` — never attempts to bypass anti-bot walls).
- **Hybrid Live Extraction Engine**:
  1. **Direct JSON API** (`httpx`) for Alamo Drafthouse per-session seat maps, optional SeatGeek/Ticketmaster discovery, and optional Amtraker v3 rail status.
  2. **Chrome CDP Attach (`connect_over_cdp`)** to reuse your own running Chrome session (`--remote-debugging-port=9222`) on Atom Tickets, Fandango, Ticketmaster, or StubHub, including **1-tap open ticketing tab discovery**.
  3. **Playwright Live Session** intercepting XHR/GraphQL seat-map JSON responses with DOM/ARIA seat-button fallback.

## Quick Start

```bash
uv venv .venv
uv pip install --python .venv/bin/python -e ".[dev]"

# Run full test suite (schemas, RBAC, SQLite persistence, SHA-256 auth, transport, resolver, live MCP & bridge)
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

### 2. Zero-Infra FastAPI Bridge for BucketSeat Web, Meta VR & Meta Glasses (`cloudflared` + Chrome CDP)

Run locally on your laptop with zero cloud accounts or servers — Swagger OpenAPI 3.1 docs are served at `http://127.0.0.1:8788/docs`:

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
| Tool | `resolve_event_or_trip` | Universal omnibox resolver for ticketing URLs (StubHub/TM/SeatGeek/Alamo + section IDs), flight codes (`DL402`), train numbers (`Acela 2154`), `demo://` URIs, or queries |
| Tool | `search_public_events` | Aggregate read-only listings across movies, concerts, theater, sports, flights, and trains (F1 excluded) |
| Tool | `lookup_transport_cabin` | Resolve airline/Amtrak carrier + trip number into standardized `SeatMapGrid` + `TransportMeta` |
| Tool | `find_best_seats` | Return top contiguous block for `party_size` with front-row warning & THX/SMPTE optics |
| Tool | `get_seat_optics` | Compute `FOV °`, `neckPitch °`, `offAxis °`, `distance (ft)`, and `thxBand` for a specific seat |
| Tool | `list_active_browser_tabs` | Admin-only: list open Atom, Fandango, Alamo, Ticketmaster & StubHub Chrome tabs (filters out all private tabs) |
| Tool | `get_audit_log` | Query SQLite (`~/.bucketseat-mcp/state.db`) structured audit log (user, provider, transport, latency, cost) |
| Tool | `get_provider_health` | Per-provider circuit-breaker state, failure counts, and live transport matrix |
| Tool | `get_budget_status` | Per-user role, remaining daily API calls, browser session quota, and USD budget |
| Tool | `reset_provider_circuit` | Admin-only circuit-breaker reset + cache flush |
| Resource | `bucketseat://schemas/v1` | Draft 2020-12 JSON Schemas (v1 + v2 backwards-compatible) |
| Resource | `bucketseat://schemas/v2` | Draft 2020-12 JSON Schemas including v2 transport, sports, search, and resolver payloads |
| Resource | `bucketseat://providers/supported` | Supported ticketing/transport providers, capabilities, and `excludedCategories` |

## FastAPI Bridge Endpoints (OpenAPI 3.1 at `/openapi.json`)

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/api/mcp/health` | Service status (`0.2.0`), caller identity, provider circuit states, and excluded categories |
| `GET` | `/api/mcp/budget` | Per-user RBAC & persistent SQLite daily budget snapshot |
| `GET` | `/api/mcp/tabs` | Admin-only live Chrome CDP open ticketing tabs (private tabs filtered out) |
| `GET` | `/api/mcp/audit` | Recent SQLite audit-log entries scoped to caller role |
| `GET` | `/api/mcp/schemas` | Draft 2020-12 JSON Schemas for cross-app validation |
| `POST` | `/api/mcp/inspect` | Inspect a live ticketing or `demo://` URL |
| `POST` | `/api/mcp/resolve` | Universal resolver for URLs, flights, trains, `demo://`, or search queries |
| `GET` | `/api/mcp/search` | Search aggregated public events (offline catalog + optional live SeatGeek/Ticketmaster) |
| `GET` | `/api/mcp/transport` | Look up aircraft or railcar cabin layout by `carrier` and `number` |
