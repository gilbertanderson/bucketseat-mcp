"""CLI entrypoint for BucketSeat MCP (`stdio`, `streamable-http`, or FastAPI `bridge`)."""

from __future__ import annotations

import argparse

import uvicorn

from .http_bridge import create_http_bridge
from .server import create_mcp_server
from .service import BucketSeatMcpService


def main() -> None:
    parser = argparse.ArgumentParser(prog="bucketseat-mcp", description="BucketSeat real-time seat availability MCP server")
    parser.add_argument(
        "--transport",
        choices=["stdio", "streamable-http", "bridge"],
        default="stdio",
        help="stdio (Claude/Cursor/Antigravity MCP), streamable-http (remote MCP), or bridge (FastAPI JSON API for BucketSeat UI)",
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8788)
    args = parser.parse_args()

    svc = BucketSeatMcpService()
    if args.transport == "bridge":
        app = create_http_bridge(svc)
        uvicorn.run(app, host=args.host, port=args.port)
        return

    mcp, _ = create_mcp_server(svc)
    if args.transport == "streamable-http":
        mcp.run(transport="streamable-http", host=args.host, port=args.port)
    else:
        mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
