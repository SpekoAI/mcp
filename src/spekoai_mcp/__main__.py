"""CLI entrypoint for the hosted HTTP MCP server.

The server exposes one protected, stateless MCP endpoint at `/mcp`. It accepts
Better Auth OAuth access tokens and Speko API keys as bearer credentials.
"""

from __future__ import annotations

import argparse
import logging

import uvicorn

from spekoai_mcp.auth import build_auth
from spekoai_mcp.cloud_logging import configure_cloud_logging
from spekoai_mcp.server import MCP_PATH, create_app

logger = logging.getLogger("spekoai_mcp")


def main() -> None:
    parser = argparse.ArgumentParser(prog="spekoai-mcp", description=__doc__)
    parser.add_argument("--host", default="0.0.0.0", help="HTTP bind host (default: 0.0.0.0).")
    parser.add_argument("--port", type=int, default=8080, help="HTTP bind port (default: 8080).")
    args = parser.parse_args()

    # JSON lines with a Cloud Logging `severity`, FastMCP's records included.
    configure_cloud_logging(logging.INFO)
    # httpx logs every request URL at INFO; audio_url includes signed recording
    # URLs whose query string is a credential.
    logging.getLogger("httpx").setLevel(logging.WARNING)

    auth = build_auth(mcp_path=MCP_PATH)
    logger.info("spekoai-mcp: running OAuth/API-key protected stateless MCP at %s.", MCP_PATH)

    app = create_app(auth=auth)
    # Trust X-Forwarded-* from the Cloud Run / load-balancer fronting
    # the container. Without this, Starlette sees scheme=http on
    # redirects and emits `Location: http://...` — any client following
    # the redirect with a bearer token would leak it over cleartext.
    # Safe to keep in public mode too; it just doesn't matter when no
    # token is involved.
    uvicorn.run(
        app,
        host=args.host,
        port=args.port,
        proxy_headers=True,
        forwarded_allow_ips="*",
        lifespan="on",
        timeout_graceful_shutdown=2,
        ws="websockets-sansio",
        # uvicorn's own config gives its loggers plain-text handlers; without
        # it they propagate to the JSON root handler.
        log_config=None,
    )


if __name__ == "__main__":
    main()
