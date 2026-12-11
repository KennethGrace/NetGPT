"""
The service module runs the engine on its own, with no model behind it:
netgpt-engine. It serves the engine's two faces over HTTP: its API (netgpt.api) at
/api/v1, for frontends in other repositories and for scripts, and its MCP tools
(netgpt.server) at /mcp, for any MCP client that speaks streamable HTTP. A client
that can show what display draws (netgpt-chat's page, with --engine) gets the
tools at /mcp/display, with display among them, and chart while the engine polls.
It polls the interface counters for as long as it runs, not only while a client is
connected.

It serves plain HTTP to whoever logs in (netgpt.auth), so bind it to an address
only trusted machines can reach. A login is a bearer token: the engine's own, from
$NETGPT_ENGINE_TOKEN, or an access token from the OpenID Connect issuer named by
--issuer (Keycloak, in dev/compose.yml) with the engine in its audience. With no
issuer and no token, a token is made up at startup and printed once. The API takes
the engine's token as the page's cookie too; /mcp only as a bearer token, since MCP
clients send headers, and only the page has a cookie to send.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import os
import secrets
import sys
import urllib.parse
from collections.abc import AsyncIterator
from pathlib import Path

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route
from starlette.types import ASGIApp, Receive, Scope, Send

from netgpt.api import COOKIE, HEADERS, build_api
from netgpt.auth import Access, Issuer, Refused
from netgpt.engine import Engine
from netgpt.inventory import Inventory
from netgpt.server import ANSWER_HEADER, DEFAULT_MAX_ANSWER, asked_limit, build_server
from netgpt.statistics import DEFAULT_INTERVAL, Poller
from netgpt.store import STORE_HELP, StoreError, check_store, open_store

TOKEN_ENV = "NETGPT_ENGINE_TOKEN"
ISSUER_ENV = "NETGPT_ISSUER"
DEFAULT_LISTEN = "127.0.0.1:8081"
MCP_PATH = "/mcp"
DISPLAY_PATH = "/mcp/display"


def listen_address(value: str) -> tuple[str, int]:
    """Parse [HOST:]PORT for an address to listen on; the host defaults to loopback."""
    host, _, port = value.rpartition(":")
    if not port.isdigit() or not 0 < int(port) < 65536:
        raise argparse.ArgumentTypeError(f"'{value}' is not [HOST:]PORT.")
    return host.strip("[]") or "127.0.0.1", int(port)


# The JSON-RPC error codes of a request the tools don't see: a login refused, and an answer limit that isn't one.
LOGIN_REFUSED = -32001
INVALID_REQUEST = -32600


def tools_refusal(message: str, status: int, code: int) -> JSONResponse:
    """
    A refusal in MCP's own terms: a JSON-RPC error, which an MCP client shows as the call's failure, in place of a
    status it can only call an error response. It answers no request by id, since the request wasn't read.
    """
    body = {"jsonrpc": "2.0", "id": None, "error": {"code": code, "message": message}}
    response = JSONResponse(body, status_code=status, headers=HEADERS)
    if status == 401:
        response.headers["WWW-Authenticate"] = "Bearer"
    return response


class ToolsGate:
    """
    An ASGI app in front of the MCP tools. It passes on the requests access admits, and answers the rest 401 (or 503,
    when the issuer can't be asked), and a request whose answer limit (ANSWER_HEADER) isn't one 400, before the tools
    see it, each as a JSON-RPC error that says why.
    """

    def __init__(self, app: ASGIApp, access: Access) -> None:
        self.app = app
        self.access = access

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            request = Request(scope)
            try:
                await self.access.admit(request)
            except Refused as refused:
                await tools_refusal(refused.message, refused.status, LOGIN_REFUSED)(scope, receive, send)
                return
            try:
                asked_limit(request.headers, None)
            except ValueError as error:
                await tools_refusal(str(error), 400, INVALID_REQUEST)(scope, receive, send)
                return
        await self.app(scope, receive, send)


def build_service(
    engine: Engine,
    token: str | None,
    max_answer: int | None = DEFAULT_MAX_ANSWER,
    host: str = "127.0.0.1",
    issuer: Issuer | None = None,
) -> Starlette:
    """
    The engine's API at /api/v1, and its MCP tools at /mcp and (with display) /mcp/display, for the token and the
    issuer's access tokens (one of them, or both), with the engine running (and polling, if it polls) as long as the
    service runs. max_answer is the most tokens one tool
    answer may have (build_server's), unless a client asks for its own in ANSWER_HEADER; the API sends whole tables.
    host is the address the service listens on: on loopback, the tools refuse a request that names any other host, so
    a page that rebinds its own name to 127.0.0.1 can't reach them.
    """
    # Stateless, with JSON answers: each request stands on its own, since the tools keep nothing between calls, so a
    # client carries on across the service's restarts. No tool sends progress, so no answer needs a stream.
    faces = [
        build_server(engine, display=display, max_answer=max_answer).streamable_http_app(
            streamable_http_path=path, stateless_http=True, json_response=True, host=host
        )
        for path, display in ((MCP_PATH, False), (DISPLAY_PATH, True))
    ]

    @contextlib.asynccontextmanager
    async def running(_: Starlette) -> AsyncIterator[None]:
        async with contextlib.AsyncExitStack() as stack:
            await stack.enter_async_context(engine.running())
            for face in faces:
                await stack.enter_async_context(face.router.lifespan_context(face))
            yield

    tools = Access(token, issuer)
    return Starlette(
        routes=[
            Mount("/api/v1", app=build_api(engine, Access(token, issuer, cookie=COOKIE))),
            Route(MCP_PATH, endpoint=ToolsGate(faces[0], tools)),
            Route(DISPLAY_PATH, endpoint=ToolsGate(faces[1], tools)),
        ],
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
        help="The most tokens one MCP tool answer may have, counting each digit as one, unless the client asks for its "
        f"own in the {ANSWER_HEADER} header. A bigger table or graph is refused with what it holds and the filters that "
        "narrow it; the API sends whole tables. 0 for no limit (default: %(default)s).",
    )
    parser.add_argument(
        "--issuer",
        metavar="URL",
        default=os.environ.get(ISSUER_ENV),
        help="Take access tokens from this OpenID Connect issuer, such as http://127.0.0.1:8180/realms/netgpt "
        f"(dev/compose.yml's Keycloak), as well as ${TOKEN_ENV} if it is set (default: ${ISSUER_ENV}).",
    )
    parser.add_argument(
        "--audience",
        help="The audience the issuer's tokens must name: the engine's URL as the issuer knows it (default: the "
        "address --listen serves at, as http://HOST:PORT).",
    )
    parser.add_argument("--log-level", default="INFO", help="Logging level, written to stderr.")
    args = parser.parse_args()
    if args.inventory is None:
        parser.error("--inventory is required (or set NETGPT_INVENTORY).")
    if args.audience and not args.issuer:
        parser.error("--audience is the audience of an issuer's tokens: give --issuer too.")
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
    token = os.environ.get(TOKEN_ENV) or None
    issuer = None
    if args.issuer:
        if urllib.parse.urlsplit(args.issuer).scheme not in ("http", "https"):
            parser.error(f"--issuer is the issuer's URL, http:// or https://, not {args.issuer!r}.")
        issuer = Issuer(args.issuer, args.audience or where)
        try:
            # Find out now if the issuer can't be reached, rather than at the first request.
            asyncio.run(issuer.check())
        except Refused as refused:
            parser.error(refused.message)
    serving = f"NetGPT engine at {where}/api/v1/ and {where}{MCP_PATH}"
    if issuer is not None:
        logins = f"access tokens from {issuer.url} for {issuer.audience}" + (f", and ${TOKEN_ENV}" if token else "")
        print(f"{serving}, for {logins}", file=sys.stderr)
    elif token:
        print(serving, file=sys.stderr)
    else:
        token = secrets.token_urlsafe(24)
        print(f"{serving} with the token {token}", file=sys.stderr)
    service = build_service(Engine(inventory, statistics=statistics), token, args.max_answer or None, host, issuer)
    uvicorn.run(service, host=host, port=port, log_level=args.log_level.lower())
