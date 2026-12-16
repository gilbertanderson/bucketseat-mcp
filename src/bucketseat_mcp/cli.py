"""CLI entrypoint for BucketSeat MCP (`stdio`, `streamable-http`, or FastAPI `bridge`)."""

from __future__ import annotations

import argparse
from urllib.parse import urlencode

import uvicorn

from .access_control import TokenAuthenticator
from .http_bridge import create_http_bridge
from .server import create_mcp_server
from .service import BucketSeatMcpService


def main() -> None:
    parser = argparse.ArgumentParser(prog="bucketseat-mcp", description="BucketSeat real-time seat availability MCP server")
    parser.add_argument(
        "--transport",
        choices=["stdio", "streamable-http", "bridge"],
        default="stdio",
        help="stdio (Claude/Cursor/Antigravity MCP), streamable-http (remote MCP), or bridge (FastAPI JSON API for BucketSeat Web/VR/Meta Glasses)",
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8788)
    args = parser.parse_args()

    svc = BucketSeatMcpService()
    if args.transport == "bridge":
        auth = TokenAuthenticator()
        app = create_http_bridge(svc, auth)
        if auth.ephemeral_admin_token:
            local_base = f"http://{args.host}:{args.port}"
            qs = urlencode({"mcp": local_base, "token": auth.ephemeral_admin_token})
            print("\n=== BucketSeat MCP Bridge (Read-Only) ===")
            print(f"SQLite state: {svc.store.path}")
            print(f"One-time Admin Token: {auth.ephemeral_admin_token}")
            print(f"Local Launch URL: https://gilbertanderson.com/bucketseat/?{qs}")
            print("For Meta VR / Meta Glasses over HTTPS (zero infra):")
            print(f"  1. Run: cloudflared tunnel --url {local_base}")
            print(f"  2. Open: https://gilbertanderson.com/bucketseat/?mcp=<https://YOUR-TUNNEL.trycloudflare.com>&token={auth.ephemeral_admin_token}\n")
        uvicorn.run(app, host=args.host, port=args.port)
        return

    mcp, _ = create_mcp_server(svc)
    if args.transport == "streamable-http":
        mcp.run(transport="streamable-http", host=args.host, port=args.port)
    else:
        mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
