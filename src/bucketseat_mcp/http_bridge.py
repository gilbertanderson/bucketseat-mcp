"""FastAPI HTTP/JSON bridge exposing BucketSeat MCP capabilities to BucketSeat Web, Meta VR & Meta Glasses."""

from __future__ import annotations

from fastapi import Depends, FastAPI, Header, HTTPException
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
        version="0.1.0",
        description="Read-only FastAPI bridge exposing BucketSeat MCP seat-map lookup, open Chrome CDP ticketing tabs, RBAC budgets, and SQLite audit logs.",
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
            "version": "0.1.0",
            "caller": {"userId": caller.user_id, "role": caller.role, "authenticated": caller.authenticated},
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

    return app
