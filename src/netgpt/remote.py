"""
The remote module is how netgpt-chat uses a netgpt-engine that runs elsewhere
(--engine) in place of an engine of its own: the engine's MCP tools over HTTP for
the model, and the engine's API passed through to the page. The chat then reads
no device and polls nothing itself, so a store has one poller however many chats
use the engine.

The chat asks for the answer limit its own context allows (ANSWER_HEADER), so a
small model gets the same refusals it would get from an engine in its own
process. It logs in to the engine with the engine's token, or as a client of the
engine's issuer (netgpt.auth.ClientCredentials), and its login travels only between
the chat and the engine: the page signs in with its own token, and the
pass-through swaps one for the other. A person signed in to the page through the
issuer (netgpt.signin) reaches the engine as themselves instead: the page's API
with their own token, and the tools too while the model answers their question.
"""

from __future__ import annotations

import contextlib
import os
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
import httpx2
from mcp import Client
from mcp_types import CallToolResult
from mcp.client.streamable_http import streamable_http_client
from pydantic import ValidationError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from netgpt.api import COOKIE, refusal, unadmitted
from netgpt.auth import Access, BearerAuth, ClientCredentials, LoginError, OnBehalf, Refused, StaticToken, TokenSource
from netgpt.primitives import Collection, DeviceInfo
from netgpt.server import ANSWER_HEADER
from netgpt.service import DISPLAY_PATH, MCP_PATH, TOKEN_ENV
from netgpt.signin import SignIn

# A program's login file for the engine's issuer, as dev/keycloak.py writes it.
CREDENTIALS_ENV = "NETGPT_ENGINE_CREDENTIALS"
CREDENTIALS_HELP = (
    "A login for the engine as a client of its issuer: a JSON file (chmod 600) with issuer, client_id, and "
    f"client_secret, as dev/keycloak.py writes it (default: ${CREDENTIALS_ENV}). Without one, the engine's own "
    f"token, from ${TOKEN_ENV}."
)

# The headers a page's request carries on to the engine, and those the engine's answer carries back.
ASKED = ("accept", "cache-control", "content-type")
ANSWERED = ("age", "cache-control", "content-type", "referrer-policy", "x-content-type-options")
# What reach asks the tools, to find out the engine has them: MCP's ping, which a stateless server answers at once.
PING = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
MCP_ACCEPT = "application/json, text/event-stream"
# A command (show, ping, ping_sweep) can take a while.
API_TIMEOUT = httpx.Timeout(300.0, connect=10.0)
REACH_TIMEOUT = httpx.Timeout(30.0, connect=10.0)


@dataclass
class LoggedInClient(Client):
    """
    An MCP client of the engine that makes sure of its login before each tool call. A login the issuer refuses then
    fails that call, with LoginError, and the next can succeed: raised from inside a request, it would end the SDK's
    session, and every call after it.
    """

    login: TokenSource | None = None

    async def call_tool(self, name: str, arguments: dict[str, Any] | None = None, *args: Any, **kwargs: Any) -> CallToolResult:
        if self.login is not None:
            await self.login.token()
        return await super().call_tool(name, arguments, *args, **kwargs)


def engine_login(credentials: Path | None) -> TokenSource:
    """The chat's login for an engine: a client of its issuer, from credentials, or else the engine's own token."""
    if credentials is not None:
        return ClientCredentials.load(credentials)
    if token := os.environ.get(TOKEN_ENV):
        return StaticToken(token)
    raise LoginError(f"--engine needs a login for the engine: --engine-credentials FILE, or its token in ${TOKEN_ENV}.")


class RemoteError(Exception):
    """The engine can't be reached, or refused the login."""


class RemoteEngine:
    """
    A netgpt-engine at url, reached with a login (its token, or a client of its
    issuer), and the inventory's devices as it listed them. reach makes one. A test
    hands in transports that reach a service in its own process; otherwise requests
    go over the network.
    """

    def __init__(
        self,
        url: str,
        login: TokenSource,
        devices: list[DeviceInfo],
        api_transport: httpx.AsyncBaseTransport | None = None,
        mcp_transport: httpx2.AsyncBaseTransport | None = None,
    ) -> None:
        self.url = url.rstrip("/")
        # The chat's own login, lent to the person whose question is being answered.
        self.login = OnBehalf(login)
        self._devices = devices
        self._api_transport = api_transport
        self._mcp_transport = mcp_transport

    @classmethod
    async def reach(
        cls,
        url: str,
        login: str | TokenSource,
        api_transport: httpx.AsyncBaseTransport | None = None,
        mcp_transport: httpx2.AsyncBaseTransport | None = None,
    ) -> RemoteEngine:
        """
        The engine at url, once it has listed its devices for the login (the engine's token, or a client of its
        issuer) and answered on its tools' endpoint: so a wrong address or login, or an engine too old to serve the
        tools, fails now rather than at the first question.
        """
        url = url.rstrip("/")
        if isinstance(login, str):
            login = StaticToken(login)
        async with httpx.AsyncClient(transport=api_transport, timeout=REACH_TIMEOUT, auth=BearerAuth(login)) as http:
            try:
                reply = await http.get(f"{url}/api/v1/devices")
                if reply.status_code == 200:
                    pinged = await http.post(f"{url}{MCP_PATH}", json=PING, headers={"Accept": MCP_ACCEPT})
            except LoginError as error:
                raise RemoteError(str(error)) from None
            except httpx.HTTPError as error:
                raise RemoteError(f"Cannot reach NetGPT's engine at {url}: {error or type(error).__name__}.") from None
        if reply.status_code in (401, 503):
            raise RemoteError(refused(url, reply, login))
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
        return cls(url, login, devices, api_transport, mcp_transport)

    def devices(self) -> list[DeviceInfo]:
        """The inventory's devices, as the engine listed them."""
        return self._devices

    @contextlib.asynccontextmanager
    async def tools(self, display: bool, max_answer: int, timeout: float) -> AsyncIterator[Client]:
        """
        An MCP client of the engine's tools: with display, for a client that can show what it draws. max_answer is
        the most tokens one answer may have, 0 for no limit, and timeout how long to wait for one.
        """
        http = httpx2.AsyncClient(
            headers={ANSWER_HEADER: str(max_answer)},
            auth=BearerAuth(self.login),
            timeout=httpx2.Timeout(timeout, connect=10.0),
            transport=self._mcp_transport,
        )
        endpoint = f"{self.url}{DISPLAY_PATH if display else MCP_PATH}"
        async with http, LoggedInClient(streamable_http_client(endpoint, http_client=http), login=self.login) as client:
            yield client

    def api(self, page: str | Access, sign_in: SignIn | None = None) -> Starlette:
        """
        The engine's API for a page: a request page admits (the page's token, in the cookie it names or as a bearer token)
        goes on to the engine with the chat's login, and one from a person signed in through sign_in with their own;
        the engine's answer comes back. Mount it at /api/v1.
        """
        if isinstance(page, str):
            page = Access(page, cookie=COOKIE)
        own = BearerAuth(self.login.own)

        async def forward(request: Request) -> Response:
            try:
                held = request.cookies.get(page.cookie or COOKIE, "")
                signed_in = await sign_in.session(held) if sign_in is not None else None
                if signed_in is None:
                    await page.admit(request)
            except LoginError as error:
                return refusal(str(error), 503)
            except Refused as refused:
                return unadmitted(refused)
            auth = BearerAuth(signed_in) if signed_in is not None else own
            route = request.path_params["route"]
            if any(part in (".", "..") for part in route.split("/")):
                return refusal(f"There is no route {route!r}.", 404)
            headers = {name: request.headers[name] for name in ASKED if name in request.headers}
            target = f"{self.url}/api/v1/{quote(route, safe='/')}"
            if request.url.query:
                target += f"?{request.url.query}"
            async with httpx.AsyncClient(transport=self._api_transport, timeout=API_TIMEOUT, auth=auth) as http:
                try:
                    reply = await http.request(request.method, target, content=await request.body(), headers=headers)
                except LoginError as error:
                    return refusal(str(error), 502)
                except httpx.HTTPError as error:
                    message = f"NetGPT's engine at {self.url} didn't answer: {error or type(error).__name__}."
                    return refusal(message, 502)
            answered = {name: reply.headers[name] for name in ANSWERED if name in reply.headers}
            return Response(reply.content, status_code=reply.status_code, headers=answered)

        return Starlette(routes=[Route("/{route:path}", forward, methods=["GET", "POST"])])


def refused(url: str, reply: httpx.Response, login: TokenSource) -> str:
    """Why the engine refused a login, in its words, and what to do about it."""
    if not isinstance(login, ClientCredentials):
        return (
            f"NetGPT's engine at {url} refused the token: set ${TOKEN_ENV} to the one it runs with, or log in as a "
            "client of its issuer (--engine-credentials)."
        )
    try:
        why = str(reply.json()["error"])
    except (ValueError, KeyError, TypeError):
        why = f"It answered {reply.status_code}."
    return f"NetGPT's engine at {url} refused {login.client_id}'s token from {login.issuer}: {why}"
