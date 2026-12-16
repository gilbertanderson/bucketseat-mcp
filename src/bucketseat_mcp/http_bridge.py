"""FastAPI HTTP/JSON bridge exposing BucketSeat MCP capabilities to the BucketSeat Web/VR/MR UI."""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from .schemas import SessionMode, export_json_schemas
from .service import BucketSeatMcpService


class InspectRequest(BaseModel):
    url: str = Field(..., min_length=4, description="Ticketing URL (Atom, Fandango, Alamo, Ticketmaster, StubHub, or demo://)")
    party_size: int = Field(default=2, ge=1, le=8, alias="partySize")
    session_mode: SessionMode = Field(default="auto", alias="sessionMode")
    user_id: str = Field(default="local-dev", alias="userId")
    cdp_url: str | None = Field(default=None, alias="cdpUrl")

    model_config = {"populate_by_name": True}


def create_http_bridge(service: BucketSeatMcpService | None = None) -> FastAPI:
    svc = service or BucketSeatMcpService()
    app = FastAPI(
        title="BucketSeat MCP Bridge",
        version="0.1.0",
        description="FastAPI bridge exposing real-time BucketSeat MCP seat-map inspection, RBAC budgets, and provider health.",
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["*"],
    )

    @app.get("/api/mcp/health")
    def health() -> dict:
        return {
            "ok": True,
            "service": "bucketseat-mcp",
            "version": "0.1.0",
            "providers": [p.model_dump(by_alias=True) for p in svc.provider_health()],
        }

    @app.get("/api/mcp/budget")
    def budget(user_id: str = "local-dev") -> dict:
        policy = svc.acl.resolve(user_id)
        return svc.budget.snapshot(policy).model_dump(by_alias=True)

    @app.get("/api/mcp/schemas")
    def schemas() -> dict:
        return export_json_schemas()

    @app.post("/api/mcp/inspect")
    async def inspect(req: InspectRequest) -> dict:
        res = await svc.inspect_live_seat_map(
            req.url,
            party_size=req.party_size,
            session_mode=req.session_mode,
            user_id=req.user_id,
            cdp_url=req.cdp_url,
        )
        return res.model_dump(by_alias=True, exclude_none=True)

    return app
