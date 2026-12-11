"""
Tests for roles (netgpt.roles): a login with no NetGPT role is refused, a viewer
reads but runs no commands, on the API, over MCP, and through the page's model,
and the engine logs who ran each command and who was refused one. The issuer is
fakes.FakeIssuer, which gives each person and program the role a test sets.
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import AsyncIterator
from urllib.parse import urlsplit

import httpx
import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from starlette.applications import Starlette

from netgpt.auth import Issuer
from netgpt.chat import Chat
from netgpt.engine import Engine
from netgpt.inventory import Inventory
from netgpt.roles import COMMANDS, COMMANDS_LOG, VIEWER
from netgpt.server import build_server
from netgpt.service import MCP_PATH, build_service
from netgpt.signin import SignIn
from netgpt.web import build_app

from fakes import FakeIssuer, FakePlatform, ScriptedOllama, calls, says

SERVED = "http://127.0.0.1:8081"
PAGE = "http://netgpt.test"
CLIENT = "netgpt-chat"
SHOW = {"device": "leaf1", "command": "show version"}


@pytest.fixture
def fake() -> FakeIssuer:
    """An issuer where ada operates, and bea and xspace only view."""
    issuer = FakeIssuer(audience=SERVED)
    issuer.roles.update({"bea": VIEWER, "xspace": VIEWER})
    return issuer


@pytest.fixture
async def service(inventory: Inventory, fake: FakeIssuer) -> AsyncIterator[Starlette]:
    """netgpt-engine on the fake platform, taking the fake issuer's tokens, running for the test."""
    built = build_service(
        Engine(inventory, platforms={"fake": FakePlatform}), None, issuer=Issuer(fake.url, SERVED, transport=fake.transport)
    )
    async with built.router.lifespan_context(built):
        yield built


def api(service: Starlette, token: str) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(service), base_url=SERVED, headers={"Authorization": f"Bearer {token}"}
    )


@contextlib.asynccontextmanager
async def tools(service: Starlette, token: str) -> AsyncIterator[Client]:
    """An MCP client of the engine's tools, logged in with token."""
    http = httpx2.AsyncClient(
        transport=httpx2.ASGITransport(service), base_url=SERVED, headers={"Authorization": f"Bearer {token}"}
    )
    async with http, Client(streamable_http_client(f"{SERVED}{MCP_PATH}", http_client=http)) as client:
        yield client


@pytest.mark.anyio
async def test_a_login_with_no_netgpt_role_is_refused_saying_which_to_give(service: Starlette, fake: FakeIssuer) -> None:
    # Every person in a Keycloak realm has its default roles, which give nothing here.
    nobody = fake.mint(preferred_username="cy", realm_access={"roles": ["default-roles-netgpt"]})
    async with api(service, nobody) as client:
        refused = await client.get("/api/v1/devices")
        assert refused.status_code == 403 and "www-authenticate" not in refused.headers
        assert refused.json()["error"] == (
            "cy has no NetGPT role: give them netgpt-viewer to read the network, or netgpt-operator to run commands too."
        )
        listed = await client.post(
            MCP_PATH,
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            headers={"Accept": "application/json, text/event-stream"},
        )
        assert listed.status_code == 403 and listed.json()["error"]["message"].startswith("cy has no NetGPT role")


@pytest.mark.anyio
async def test_a_viewer_reads_the_network_and_runs_no_commands_on_the_api(
    service: Starlette, fake: FakeIssuer, commands_run: list[str]
) -> None:
    async with api(service, fake.program_token("xspace")) as viewer, api(service, fake.mint()) as operator:
        assert (await viewer.get("/api/v1/devices")).status_code == 200
        assert (await viewer.get("/api/v1/tables/routes")).status_code == 200
        for path, body in (("/api/v1/show", SHOW), ("/api/v1/ping", {"device": "leaf1", "destination": "192.0.2.1"})):
            refused = await viewer.post(path, json=body)
            assert refused.status_code == 403, path
            assert refused.json()["error"].startswith("xspace may read the network but not run commands on its devices")
            assert "needs the netgpt-operator role" in refused.json()["error"]
        # Refused before it reached a device.
        assert commands_run == []
        assert (await operator.post("/api/v1/show", json=SHOW)).status_code == 200
        assert commands_run == ["show version"]


@pytest.mark.anyio
async def test_a_viewer_s_tool_calls_read_and_its_commands_are_refused_with_the_role_they_need(
    service: Starlette, fake: FakeIssuer, commands_run: list[str]
) -> None:
    async with tools(service, fake.mint(preferred_username="bea")) as viewer:
        assert not (await viewer.call_tool("list_devices", {})).is_error
        refused = await viewer.call_tool("show", SHOW)
        assert refused.is_error
        assert "bea may read the network but not run commands" in refused.content[0].text
        assert "netgpt-operator" in refused.content[0].text
    async with tools(service, fake.mint()) as operator:
        shown = await operator.call_tool("show", SHOW)
        assert not shown.is_error and commands_run == ["show version"]


@pytest.mark.anyio
async def test_a_viewer_s_model_is_offered_no_commands_and_told_why(service: Starlette, fake: FakeIssuer) -> None:
    async with tools(service, fake.mint(preferred_username="bea")) as viewer:
        offered = {tool.name for tool in (await viewer.list_tools()).tools}
        assert "list_devices" in offered and not offered & COMMANDS
        assert viewer.instructions is not None and viewer.instructions.endswith(
            "show, ping, and ping_sweep aren't offered: bea may read the network, but running commands on its devices "
            "needs the netgpt-operator role. Answer from the typed tools, and say when a command would settle it.\n"
        )
    async with tools(service, fake.mint()) as operator:
        assert COMMANDS <= {tool.name for tool in (await operator.list_tools()).tools}
        assert operator.instructions is not None and "aren't offered" not in operator.instructions


@pytest.mark.anyio
async def test_the_engine_logs_who_ran_each_command_and_who_was_refused_one(
    service: Starlette, fake: FakeIssuer, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO, logger=COMMANDS_LOG):
        async with api(service, fake.mint()) as ada, api(service, fake.program_token("xspace")) as xspace:
            await ada.post("/api/v1/show", json=SHOW)
            await ada.post("/api/v1/ping", json={"device": "leaf1", "destination": "192.0.2.1"})
            await xspace.post("/api/v1/show", json=SHOW)
        async with tools(service, fake.mint(preferred_username="bea")) as bea:
            await bea.call_tool("ping", {"device": "leaf2", "destination": "192.0.2.9"})
    logged = [(record.levelname, record.getMessage()) for record in caplog.records if record.name == COMMANDS_LOG]
    assert logged == [
        ("INFO", "ada ran show on leaf1: show version"),
        ("INFO", "ada ran ping from leaf1 to 192.0.2.1 (network instance default)"),
        ("WARNING", "xspace was refused show on leaf1"),
        ("WARNING", "bea was refused ping from leaf2"),
    ]


async def signed_in(page: httpx.AsyncClient, fake: FakeIssuer, username: str) -> httpx.Response:
    started = await page.get("/sign-in")
    back = urlsplit(fake.authorize(started.headers["location"], username))
    return await page.get(f"{back.path}?{back.query}")


@pytest.mark.anyio
async def test_a_page_with_its_own_engine_holds_its_people_to_their_roles(
    inventory: Inventory, fake: FakeIssuer, commands_run: list[str]
) -> None:
    sign_in = SignIn(fake.url, CLIENT, fake.clients[CLIENT], transport=fake.transport)
    fake.roles["cy"] = "default-roles-netgpt"
    ollama = ScriptedOllama(
        calls("show", SHOW),
        says("I may not run commands, so I can't see leaf1's version."),
        calls("show", SHOW),
        says("leaf1 runs the fake platform."),
    )
    async with contextlib.AsyncExitStack() as stack:
        engine = Engine(inventory, platforms={"fake": FakePlatform})
        client = await stack.enter_async_context(Client(build_server(engine, display=True)))
        http = await stack.enter_async_context(ollama.client())
        chat = Chat(client, http, "scripted", {})
        await chat.start()
        app = build_app(chat, None, engine, sign_in)

        def browser() -> httpx.AsyncClient:
            return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=PAGE)

        async with browser() as nobody, browser() as bea, browser() as ada:
            # Someone with no NetGPT role signs in at the issuer, but not to the page.
            refused = await signed_in(nobody, fake, "cy")
            assert refused.status_code == 400 and "cy has no NetGPT role" in refused.text
            assert (await nobody.get("/api/conversation")).status_code == 401
            await signed_in(bea, fake, "bea")
            await signed_in(ada, fake, "ada")
            assert (await bea.post("/api/v1/show", json=SHOW)).status_code == 403
            # The model working for a viewer isn't offered the commands, and if it calls one anyway, it is refused:
            # the tool calls in the page's own process are held to the asker's roles too.
            await bea.post("/api/ask", json={"question": "What does leaf1 run?"})
            assert not {tool["function"]["name"] for tool in ollama.requests[0]["tools"]} & COMMANDS
            assert commands_run == []
            failed = next(message for message in chat.messages if message.get("tool_name") == "show")
            assert "bea may read the network but not run commands" in failed["content"]
            await ada.post("/api/ask", json={"question": "And now?"})
            assert COMMANDS <= {tool["function"]["name"] for tool in ollama.requests[2]["tools"]}
            assert commands_run == ["show version"]
            # Between questions, the page's engine answers for no one in particular.
            assert engine.answering is None


@pytest.mark.anyio
async def test_a_role_taken_away_signs_the_person_out_at_the_next_renewal(inventory: Inventory, fake: FakeIssuer) -> None:
    now = [1000.0]
    sign_in = SignIn(fake.url, CLIENT, fake.clients[CLIENT], transport=fake.transport, clock=lambda: now[0])
    async with contextlib.AsyncExitStack() as stack:
        engine = Engine(inventory, platforms={"fake": FakePlatform})
        client = await stack.enter_async_context(Client(build_server(engine)))
        chat = Chat(client, await stack.enter_async_context(ScriptedOllama().client()), "scripted", {})
        await chat.start()
        page = await stack.enter_async_context(
            httpx.AsyncClient(transport=httpx.ASGITransport(app=build_app(chat, None, engine, sign_in)), base_url=PAGE)
        )
        await signed_in(page, fake, "bea")
        assert (await page.get("/api/conversation")).json()["person"] == "bea"
        fake.roles["bea"] = "default-roles-netgpt"
        now[0] += fake.lifetime + 1
        assert (await page.get("/api/conversation")).status_code == 401
