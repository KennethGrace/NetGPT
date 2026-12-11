"""
The remote module is how netgpt-chat uses a netgpt-engine that runs elsewhere
(--engine) in place of an engine of its own: the engine's MCP tools over HTTP for
the model, and the engine's API passed through to the page. The chat then reads
no device and polls nothing itself, so a store has one poller however many chats
use the engine.

The chat asks for the answer limit its own context allows (ANSWER_HEADER), so a
small model gets the same refusals it would get from an engine in its own
process. The engine's token travels only between the chat and the engine: the
page signs in with its own, and the pass-through swaps one for the other.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from urllib.parse import quote

import httpx
import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from pydantic import ValidationError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from netgpt.api import holds_token, refusal
from netgpt.primitives import Collection, DeviceInfo
from netgpt.server import ANSWER_HEADER
from netgpt.service import DISPLAY_PATH, MCP_PATH, TOKEN_ENV

# The headers a page's request carries on to the engine, and those the engine's answer carries back.
ASKED = ("accept", "cache-control", "content-type")
ANSWERED = ("age", "cache-control", "content-type", "referrer-policy", "x-content-type-options")
# What reach asks the tools, to find out the engine has them: MCP's ping, which a stateless server answers at once.
PING = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
MCP_ACCEPT = "application/json, text/event-stream"
# A command (show, ping, ping_sweep) can take a while.
API_TIMEOUT = httpx.Timeout(300.0, connect=10.0)
REACH_TIMEOUT = httpx.Timeout(30.0, connect=10.0)


class RemoteError(Exception):
    """The engine can't be reached, or refused the token."""


class RemoteEngine:
    """
    A netgpt-engine at url, reached with its token, and the inventory's devices as it
    listed them. reach makes one. A test hands in transports that reach a service in
    its own process; otherwise requests go over the network.
    """

    def __init__(
        self,
        url: str,
        token: str,
        devices: list[DeviceInfo],
        api_transport: httpx.AsyncBaseTransport | None = None,
        mcp_transport: httpx2.AsyncBaseTransport | None = None,
    ) -> None:
        self.url = url.rstrip("/")
        self.token = token
        self._devices = devices
        self._api_transport = api_transport
        self._mcp_transport = mcp_transport

    @classmethod
    async def reach(
        cls,
        url: str,
        token: str,
        api_transport: httpx.AsyncBaseTransport | None = None,
        mcp_transport: httpx2.AsyncBaseTransport | None = None,
    ) -> RemoteEngine:
        """
        The engine at url, once it has listed its devices for the token and answered on its tools' endpoint: so a
        wrong address or token, or an engine too old to serve the tools, fails now rather than at the first question.
        """
        url = url.rstrip("/")
        bearer = {"Authorization": f"Bearer {token}"}
        async with httpx.AsyncClient(transport=api_transport, timeout=REACH_TIMEOUT) as http:
            try:
                reply = await http.get(f"{url}/api/v1/devices", headers=bearer)
                if reply.status_code == 200:
                    pinged = await http.post(f"{url}{MCP_PATH}", json=PING, headers={**bearer, "Accept": MCP_ACCEPT})
            except httpx.HTTPError as error:
                raise RemoteError(f"Cannot reach NetGPT's engine at {url}: {error or type(error).__name__}.") from None
        if reply.status_code == 401:
            raise RemoteError(f"NetGPT's engine at {url} refused the token: set ${TOKEN_ENV} to the one it runs with.")
        try:
            reply.raise_for_status()
            devices = Collection[DeviceInfo].model_validate(reply.json()).items
        except (httpx.HTTPError, ValueError, ValidationError):
            raise RemoteError(
                f"{url} answered {reply.status_code} when asked for its devices: is it netgpt-engine?"
            ) from None
        if pinged.status_code != 200:
            raise RemoteError(
                f"NetGPT's engine at {url} has no MCP tools at {MCP_PATH} (it answered {pinged.status_code}): it is "
                "older than this netgpt-chat. Restart it from this version."
            )
        return cls(url, token, devices, api_transport, mcp_transport)

    def devices(self) -> list[DeviceInfo]:
        """The inventory's devices, as the engine listed them."""
        return self._devices

    @contextlib.asynccontextmanager
    async def tools(self, display: bool, max_answer: int, timeout: float) -> AsyncIterator[Client]:
        """
        An MCP client of the engine's tools: with display, for a client that can show what it draws. max_answer is
        the most tokens one answer may have, 0 for no limit, and timeout how long to wait for one.
        """
        headers = {"Authorization": f"Bearer {self.token}", ANSWER_HEADER: str(max_answer)}
        http = httpx2.AsyncClient(
            headers=headers, timeout=httpx2.Timeout(timeout, connect=10.0), transport=self._mcp_transport
        )
        endpoint = f"{self.url}{DISPLAY_PATH if display else MCP_PATH}"
        async with http, Client(streamable_http_client(endpoint, http_client=http)) as client:
            yield client

    def api(self, page_token: str) -> Starlette:
        """
        The engine's API for a page: a request holding the page's token (its cookie, or as a bearer token) goes on
        to the engine with the engine's, and the engine's answer comes back. Mount it at /api/v1.
        """
        expected = page_token.encode()

        async def forward(request: Request) -> Response:
            if not holds_token(request, expected):
                return refusal("Send the token: Authorization: Bearer <token>.", 401)
            route = request.path_params["route"]
            if any(part in (".", "..") for part in route.split("/")):
                return refusal(f"There is no route {route!r}.", 404)
            headers = {name: request.headers[name] for name in ASKED if name in request.headers}
            headers["Authorization"] = f"Bearer {self.token}"
            target = f"{self.url}/api/v1/{quote(route, safe='/')}"
            if request.url.query:
                target += f"?{request.url.query}"
            async with httpx.AsyncClient(transport=self._api_transport, timeout=API_TIMEOUT) as http:
                try:
                    reply = await http.request(request.method, target, content=await request.body(), headers=headers)
                except httpx.HTTPError as error:
                    message = f"NetGPT's engine at {self.url} didn't answer: {error or type(error).__name__}."
                    return refusal(message, 502)
            answered = {name: reply.headers[name] for name in ANSWERED if name in reply.headers}
            return Response(reply.content, status_code=reply.status_code, headers=answered)

        return Starlette(routes=[Route("/{route:path}", forward, methods=["GET", "POST"])])
