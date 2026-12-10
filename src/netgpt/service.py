"""
The service module runs the engine on its own, with no model behind it:
netgpt-engine. It serves the engine's two faces over HTTP: its API (netgpt.api) at
/api/v1, for frontends in other repositories and for scripts, and its MCP tools
(netgpt.server) at /mcp, for any MCP client that speaks streamable HTTP. It polls
the interface counters for as long as it runs, not only while a client is
connected.

It serves plain HTTP to whoever holds the token, so bind it to an address only
trusted machines can reach. The token comes from $NETGPT_ENGINE_TOKEN, or is made
up at startup and printed once. /mcp takes it only as a bearer token: MCP clients
send headers, and only the page has a cookie to send.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import os
import secrets
import sys
from collections.abc import AsyncIterator
from pathlib import Path

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.routing import Mount, Route
from starlette.types import ASGIApp, Receive, Scope, Send

from netgpt.api import build_api, holds_token, refusal
from netgpt.engine import Engine
from netgpt.inventory import Inventory
from netgpt.server import DEFAULT_MAX_ANSWER, build_server
from netgpt.statistics import DEFAULT_INTERVAL, Poller
from netgpt.store import STORE_HELP, StoreError, check_store, open_store

TOKEN_ENV = "NETGPT_ENGINE_TOKEN"
DEFAULT_LISTEN = "127.0.0.1:8081"
MCP_PATH = "/mcp"


def listen_address(value: str) -> tuple[str, int]:
    """Parse [HOST:]PORT for an address to listen on; the host defaults to loopback."""
    host, _, port = value.rpartition(":")
    if not port.isdigit() or not 0 < int(port) < 65536:
        raise argparse.ArgumentTypeError(f"'{value}' is not [HOST:]PORT.")
    return host.strip("[]") or "127.0.0.1", int(port)


class BearerOnly:
    """An ASGI app that passes on the requests carrying the token as a bearer token, and answers the rest 401."""

    def __init__(self, app: ASGIApp, token: str) -> None:
        self.app = app
        self.expected = token.encode()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and not holds_token(Request(scope), self.expected, cookie=False):
            response = refusal("Send the token: Authorization: Bearer <token>.", 401)
            response.headers["WWW-Authenticate"] = "Bearer"
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


def build_service(engine: Engine, token: str, max_answer: int | None = DEFAULT_MAX_ANSWER, host: str = "127.0.0.1") -> Starlette:
    """
    The engine's API at /api/v1 and its MCP tools at /mcp, both for the token, with the engine running (and polling,
    if it polls) as long as the service runs. max_answer is the most tokens one tool answer may have (build_server's);
    the API sends whole tables. host is the address the service listens on: on loopback, /mcp refuses a request that
    names any other host, so a page that rebinds its own name to 127.0.0.1 can't reach it.
    """
    # Stateless, with JSON answers: each request stands on its own, since the tools keep nothing between calls, so a
    # client carries on across the service's restarts. No tool sends progress, so no answer needs a stream.
    tools = build_server(engine, max_answer=max_answer).streamable_http_app(
        streamable_http_path=MCP_PATH, stateless_http=True, json_response=True, host=host
    )

    @contextlib.asynccontextmanager
    async def running(_: Starlette) -> AsyncIterator[None]:
        async with engine.running(), tools.router.lifespan_context(tools):
            yield

    return Starlette(
        routes=[Mount("/api/v1", app=build_api(engine, token)), Route(MCP_PATH, endpoint=BearerOnly(tools, token))],
        lifespan=running,
    )


def main() -> None:
    """Serve the engine's API over HTTP until interrupted."""
    parser = argparse.ArgumentParser(
        description="Serve NetGPT's engine over HTTP, with no model behind it: the API at /api/v1, and the MCP tools at /mcp."
    )
    parser.add_argument(
        "--inventory",
        type=Path,
        default=os.environ.get("NETGPT_INVENTORY"),
        help="Path to the inventory YAML file (default: $NETGPT_INVENTORY).",
    )
    parser.add_argument(
        "--listen",
        type=listen_address,
        default=DEFAULT_LISTEN,
        metavar="[HOST:]PORT",
        help="The address to serve on. HOST defaults to 127.0.0.1 (default: %(default)s).",
    )
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=DEFAULT_INTERVAL,
        help="Seconds between polls of every device's interface counters, which the traffic and chart routes and the "
        "interface_traffic tool read. 0 turns polling, and those, off (default: %(default)g).",
    )
    parser.add_argument("--store", metavar="memory|URL", help=STORE_HELP)
    parser.add_argument(
        "--max-answer",
        type=int,
        default=DEFAULT_MAX_ANSWER,
        help="The most tokens one MCP tool answer may have, counting each digit as one. A bigger table or graph is "
        "refused with what it holds and the filters that narrow it; the API sends whole tables. 0 for no limit "
        "(default: %(default)s).",
    )
    parser.add_argument("--log-level", default="INFO", help="Logging level, written to stderr.")
    args = parser.parse_args()
    if args.inventory is None:
        parser.error("--inventory is required (or set NETGPT_INVENTORY).")
    if args.poll_interval < 0:
        parser.error("--poll-interval can't be negative; 0 turns polling off.")

    logging.basicConfig(level=args.log_level, stream=sys.stderr)
    inventory = Inventory.load(Path(args.inventory))
    statistics = None
    if args.poll_interval > 0:
        try:
            store = open_store(args.store)
            # Find out now if the store can't be used, rather than when the service starts polling.
            asyncio.run(check_store(store))
        except StoreError as error:
            parser.error(str(error))
        statistics = Poller(inventory, interval=args.poll_interval, store=store)
    host, port = args.listen
    where = f"http://[{host}]:{port}" if ":" in host else f"http://{host}:{port}"
    token = os.environ.get(TOKEN_ENV)
    if token:
        print(f"NetGPT engine at {where}/api/v1/ and {where}{MCP_PATH}", file=sys.stderr)
    else:
        token = secrets.token_urlsafe(24)
        print(f"NetGPT engine at {where}/api/v1/ and {where}{MCP_PATH} with the token {token}", file=sys.stderr)
    service = build_service(Engine(inventory, statistics=statistics), token, args.max_answer or None, host)
    uvicorn.run(service, host=host, port=port, log_level=args.log_level.lower())
