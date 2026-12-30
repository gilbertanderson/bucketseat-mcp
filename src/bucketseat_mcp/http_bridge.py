"""FastAPI HTTP/JSON bridge exposing BucketSeat MCP capabilities to BucketSeat Web, Meta VR & Meta Glasses."""

from __future__ import annotations

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from .access_control import AuthenticatedCaller, TokenAuthenticator
from .schemas import SessionMode, export_json_schemas
from .service import BucketSeatMcpService


class InspectRequest(BaseModel):
    url: str = Field(..., min_length=4, description="Ticketing URL (Atom, Fandango, Alamo, Ticketmaster, StubHub, or demo://)")
    party_size: int = Field(default=2, ge=1, le=8, alias="partySize")
    session_mode: SessionMode = Field(default="auto", alias="sessionMode")
    cdp_url: str | None = Field(default=None, alias="cdpUrl")

    model_config = {"populate_by_name": True}


class ResolveRequest(BaseModel):
    input: str = Field(..., min_length=1, description="Ticketing URL, flight code (DL402), train number (Acela 2154), demo:// URI, or search query")
    party_size: int = Field(default=2, ge=1, le=8, alias="partySize")
    session_mode: SessionMode = Field(default="auto", alias="sessionMode")
    cdp_url: str | None = Field(default=None, alias="cdpUrl")

    model_config = {"populate_by_name": True}


def _extract_raw_token(authorization: str | None, x_api_key: str | None) -> str | None:
    if authorization and authorization.lower().startswith("bearer "):
        return authorization[7:].strip() or None
    if x_api_key:
        return x_api_key.strip() or None
    return None


def create_http_bridge(
    service: BucketSeatMcpService | None = None,
    authenticator: TokenAuthenticator | None = None,
) -> FastAPI:
    svc = service or BucketSeatMcpService()
    auth = authenticator or TokenAuthenticator()

    app = FastAPI(
        title="BucketSeat MCP Bridge",
        version="0.2.0",
        description=(
            "Read-only FastAPI/OpenAPI 3.1 bridge exposing BucketSeat MCP v2 seat-map lookup, universal URL/flight/train "
            "resolution, public event search, open Chrome CDP ticketing tabs, RBAC budgets, and SQLite audit logs."
        ),
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["*"],
    )

    def resolve_caller(
        authorization: str | None = Header(default=None),
        x_api_key: str | None = Header(default=None),
    ) -> AuthenticatedCaller:
        caller = auth.authenticate(_extract_raw_token(authorization, x_api_key))
        if caller is None:
            raise HTTPException(status_code=401, detail="Invalid or missing API token.")
        return caller

    @app.get("/api/mcp/health")
    def health(caller: AuthenticatedCaller = Depends(resolve_caller)) -> dict:
        return {
            "ok": True,
            "service": "bucketseat-mcp",
            "version": "0.2.0",
            "caller": {"userId": caller.user_id, "role": caller.role, "authenticated": caller.authenticated},
            "excludedCategories": ["f1_grandstands"],
            "providers": [p.model_dump(by_alias=True) for p in svc.provider_health()],
        }

    @app.get("/api/mcp/budget")
    def budget(caller: AuthenticatedCaller = Depends(resolve_caller)) -> dict:
        policy = svc.acl.resolve(caller.user_id, role_override=caller.role)
        return svc.budget.snapshot(policy).model_dump(by_alias=True)

    @app.get("/api/mcp/tabs")
    async def tabs(cdp_url: str | None = None, caller: AuthenticatedCaller = Depends(resolve_caller)) -> dict:
        return await svc.list_active_browser_tabs(
            user_id=caller.user_id,
            role_override=caller.role,
            cdp_url=cdp_url,
        )

    @app.get("/api/mcp/audit")
    def audit(limit: int = 25, caller: AuthenticatedCaller = Depends(resolve_caller)) -> dict:
        return svc.get_audit_log(limit=limit, user_id=caller.user_id, role_override=caller.role)

    @app.get("/api/mcp/schemas")
    def schemas() -> dict:
        return export_json_schemas()

    @app.post("/api/mcp/inspect")
    async def inspect(req: InspectRequest, caller: AuthenticatedCaller = Depends(resolve_caller)) -> dict:
        res = await svc.inspect_live_seat_map(
            req.url,
            party_size=req.party_size,
            session_mode=req.session_mode,
            user_id=caller.user_id,
            role_override=caller.role,
            cdp_url=req.cdp_url,
        )
        return res.model_dump(by_alias=True, exclude_none=True)

    @app.post("/api/mcp/resolve")
    async def resolve(req: ResolveRequest, caller: AuthenticatedCaller = Depends(resolve_caller)) -> dict:
        res = await svc.resolve_event_or_trip(
            req.input,
            party_size=req.party_size,
            session_mode=req.session_mode,
            user_id=caller.user_id,
            role_override=caller.role,
            cdp_url=req.cdp_url,
        )
        return res.model_dump(by_alias=True, exclude_none=True)

    @app.get("/api/mcp/search")
    async def search(
        query: str = Query(default=""),
        category: str = Query(default="all"),
        postal_code: str = Query(default="78724", alias="postalCode"),
        date: str | None = Query(default=None),
        party_size: int = Query(default=2, ge=1, le=8, alias="partySize"),
        caller: AuthenticatedCaller = Depends(resolve_caller),
    ) -> dict:
        res = await svc.search_public_events(
            query=query,
            category=category,
            postal_code=postal_code,
            date=date,
            party_size=party_size,
            user_id=caller.user_id,
            role_override=caller.role,
        )
        return res.model_dump(by_alias=True, exclude_none=True)

    @app.get("/api/mcp/transport")
    async def transport(
        carrier: str = Query(..., min_length=1),
        number: str = Query(..., min_length=1),
        date: str | None = Query(default=None),
        party_size: int = Query(default=2, ge=1, le=8, alias="partySize"),
        allow_live_enrichment: bool = Query(default=False, alias="allowLiveEnrichment"),
        caller: AuthenticatedCaller = Depends(resolve_caller),
    ) -> dict:
        res = await svc.lookup_transport_cabin(
            carrier,
            number,
            date=date,
            party_size=party_size,
            user_id=caller.user_id,
            role_override=caller.role,
            allow_live_enrichment=allow_live_enrichment,
        )
        return res.model_dump(by_alias=True, exclude_none=True)

    return app
