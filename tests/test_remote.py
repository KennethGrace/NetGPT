"""
Tests for netgpt-chat on a netgpt-engine elsewhere (--engine): reaching the engine,
its tools over HTTP with the chat's own answer limit, a conversation through them,
and the page reading the engine's API through the chat. The engine is a service in
the test's own process, reached through transports that hand it each request.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import AsyncIterator

import httpx
import httpx2
import pytest
from starlette.applications import Starlette

from netgpt.api import COOKIE
from netgpt.auth import ClientCredentials, Issuer
from netgpt.chat import Chat
from netgpt.engine import Engine
from netgpt.inventory import Inventory
from netgpt.remote import RemoteEngine, RemoteError
from netgpt.service import build_service
from netgpt.statistics import Poller
from netgpt.web import build_app

from fakes import FakeIssuer, FakePlatform, ScriptedOllama, calls, says

ENGINE_TOKEN = "correct-horse-battery-staple"
PAGE_TOKEN = "tr0ub4dor-and-3"
SERVED = "http://127.0.0.1:8081"


@pytest.fixture
async def service(inventory: Inventory) -> AsyncIterator[Starlette]:
    """A netgpt-engine on the fake platform, polling, and running for the test."""
    poller = Poller(inventory, platforms={"fake": FakePlatform}, interval=30)
    service = build_service(Engine(inventory, platforms={"fake": FakePlatform}, statistics=poller), ENGINE_TOKEN)
    async with service.router.lifespan_context(service):
        yield service


async def reach(service: Starlette, token: str = ENGINE_TOKEN) -> RemoteEngine:
    return await RemoteEngine.reach(
        SERVED, token, api_transport=httpx.ASGITransport(service), mcp_transport=httpx2.ASGITransport(service)
    )


@pytest.mark.anyio
async def test_the_chat_reaches_an_engine_and_takes_its_inventory(service: Starlette) -> None:
    remote = await reach(service)
    assert [device.name for device in remote.devices()][:2] == ["leaf1", "leaf2"]


@pytest.mark.anyio
async def test_a_wrong_token_or_address_or_an_old_engine_fails_when_the_engine_is_reached(service: Starlette) -> None:
    with pytest.raises(RemoteError, match=r"refused the token: set \$NETGPT_ENGINE_TOKEN"):
        await reach(service, "guess")

    def unreachable(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Connection refused")

    with pytest.raises(RemoteError, match="Cannot reach NetGPT's engine at http://127.0.0.1:8081: Connection refused"):
        await RemoteEngine.reach(SERVED, ENGINE_TOKEN, api_transport=httpx.MockTransport(unreachable))
    elsewhere = httpx.MockTransport(lambda request: httpx.Response(404, text="Not Found"))
    with pytest.raises(RemoteError, match="answered 404 when asked for its devices: is it netgpt-engine?"):
        await RemoteEngine.reach(SERVED, ENGINE_TOKEN, api_transport=elsewhere)


    def older(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/devices":
            return httpx.Response(200, json={"items": [], "errors": []})
        return httpx.Response(404, json={"detail": "Not Found"})

    with pytest.raises(RemoteError, match="has no MCP tools at /mcp .* older than this netgpt-chat"):
        await RemoteEngine.reach(SERVED, ENGINE_TOKEN, api_transport=httpx.MockTransport(older))


@pytest.mark.anyio
async def test_the_chat_gets_the_engines_tools_with_its_own_answer_limit(service: Starlette) -> None:
    remote = await reach(service)
    async with remote.tools(display=True, max_answer=5, timeout=30) as client:
        offered = {tool.name for tool in (await client.list_tools()).tools}
        assert {"display", "chart", "interface_traffic"} <= offered
        refused = await client.call_tool("lldp_neighbors", {})
        assert refused.is_error and "more than the 5 one answer may have" in refused.content[0].text
    async with remote.tools(display=False, max_answer=0, timeout=30) as client:
        assert "display" not in {tool.name for tool in (await client.list_tools()).tools}
        assert not (await client.call_tool("lldp_neighbors", {})).is_error


@pytest.mark.anyio
async def test_a_conversation_on_an_engine_draws_what_the_model_displays(service: Starlette) -> None:
    remote = await reach(service)
    ollama = ScriptedOllama(
        calls("display", {"title": "leaf1's cables", "layer": "l2", "focus": ["leaf1"]}),
        says("leaf1 is cabled to spine1, drawn on the map."),
    )
    async with remote.tools(display=True, max_answer=2048, timeout=30) as client, ollama.client() as http:
        chat = Chat(client, http, "scripted", {"num_ctx": 32768})
        await chat.start()
        assert await chat.ask("What is leaf1 cabled to?") == "leaf1 is cabled to spine1, drawn on the map."
    drawn = next(message for message in chat.messages if message.get("tool_name") == "display")
    assert {node["id"] for node in drawn["_structured"]["nodes"]} >= {"leaf1", "spine1"}


@pytest.mark.anyio
async def test_the_page_reads_the_engines_api_through_the_chat_with_its_own_token(service: Starlette) -> None:
    remote = await reach(service)
    ollama = ScriptedOllama()
    async with remote.tools(display=True, max_answer=2048, timeout=30) as client, ollama.client() as http:
        chat = Chat(client, http, "scripted", {"num_ctx": 32768})
        await chat.start()
        page = httpx.AsyncClient(transport=httpx.ASGITransport(build_app(chat, PAGE_TOKEN, remote)), base_url=SERVED)
        async with page:
            assert (await page.get("/api/v1/devices")).status_code == 401
            # The engine's own token is no use at the page: it signs in with its own.
            assert (await page.get("/api/v1/devices", headers={"Authorization": f"Bearer {ENGINE_TOKEN}"})).status_code == 401
            page.cookies.set(COOKIE, PAGE_TOKEN)
            devices = await page.get("/api/v1/devices")
            assert devices.status_code == 200 and devices.headers["age"] == "0"
            assert [device["name"] for device in devices.json()["items"]][:2] == ["leaf1", "leaf2"]
            # Several of a parameter reach the engine as they were sent, and so does its refusal.
            view = await page.get("/api/v1/view", params=[("focus", "leaf1"), ("focus", "leaf2")])
            assert view.status_code == 200 and {"leaf1", "leaf2"} <= {node["id"] for node in view.json()["nodes"]}
            refused = await page.get("/api/v1/view", params={"focus": "leaf9"})
            assert refused.status_code == 400 and "leaf1" in refused.json()["error"]
            assert (await page.get("/api/v1/traffic")).status_code == 200
            shown = await page.post("/api/v1/show", json={"device": "leaf1", "command": "show version"})
            assert shown.status_code == 200
            about = (await page.get("/api/conversation")).json()["about"]
            assert about["platforms"] == dict(Counter(device.platform for device in remote.devices()))
            # Only the engine's API is passed through, not the rest of the engine.
            escaped = await page.get("/api/v1/%2E%2E/mcp")
            assert escaped.status_code == 404 and escaped.json()["error"] == "There is no route '../mcp'."


@pytest.mark.anyio
async def test_the_chat_logs_in_to_an_engine_as_a_client_of_its_issuer(inventory: Inventory) -> None:
    fake = FakeIssuer(audience=SERVED)
    issuer = Issuer(fake.url, SERVED, transport=fake.transport)
    service = build_service(Engine(inventory, platforms={"fake": FakePlatform}), None, issuer=issuer)
    login = ClientCredentials(fake.url, "netgpt-chat", fake.clients["netgpt-chat"], transport=fake.transport)
    async with service.router.lifespan_context(service):
        remote = await RemoteEngine.reach(
            SERVED, login, api_transport=httpx.ASGITransport(service), mcp_transport=httpx2.ASGITransport(service)
        )
        async with remote.tools(display=True, max_answer=0, timeout=30) as client, ScriptedOllama().client() as http:
            assert not (await client.call_tool("list_devices", {})).is_error
            chat = Chat(client, http, "scripted", {"num_ctx": 32768})
            await chat.start()
            page = httpx.AsyncClient(transport=httpx.ASGITransport(build_app(chat, PAGE_TOKEN, remote)), base_url=SERVED)
            async with page:
                page.cookies.set(COOKIE, PAGE_TOKEN)
                assert (await page.get("/api/v1/devices")).status_code == 200
    # One login served the reach, the tools, and the page: the token is kept until it is about to expire.
    assert fake.fetches["/realms/netgpt/protocol/openid-connect/token"] == 1


@pytest.mark.anyio
async def test_a_chat_the_issuer_or_the_engine_refuses_says_which_and_why(inventory: Inventory) -> None:
    fake = FakeIssuer(audience=SERVED)
    service = build_service(
        Engine(inventory, platforms={"fake": FakePlatform}), None, issuer=Issuer(fake.url, SERVED, transport=fake.transport)
    )
    transports = {"api_transport": httpx.ASGITransport(service), "mcp_transport": httpx2.ASGITransport(service)}
    wrong_secret = ClientCredentials(fake.url, "netgpt-chat", "guess", transport=fake.transport)
    with pytest.raises(RemoteError, match="refused netgpt-chat's login: Invalid client or Invalid client credentials"):
        await RemoteEngine.reach(SERVED, wrong_secret, **transports)
    # An engine at another address than the one Keycloak writes into the tokens.
    elsewhere = build_service(
        Engine(inventory, platforms={"fake": FakePlatform}),
        None,
        issuer=Issuer(fake.url, "http://192.0.2.10:8081", transport=fake.transport),
    )
    login = ClientCredentials(fake.url, "netgpt-chat", fake.clients["netgpt-chat"], transport=fake.transport)
    with pytest.raises(RemoteError, match=r"refused netgpt-chat's token from http://keycloak\.test/realms/netgpt: The token "
                       r"isn't for this engine: its audience must include http://192\.0\.2\.10:8081\."):
        await RemoteEngine.reach(SERVED, login, api_transport=httpx.ASGITransport(elsewhere))


@pytest.mark.anyio
async def test_a_login_refused_in_the_middle_of_a_chat_fails_that_call_and_not_the_chat(inventory: Inventory) -> None:
    fake = FakeIssuer(audience=SERVED)
    service = build_service(
        Engine(inventory, platforms={"fake": FakePlatform}), None, issuer=Issuer(fake.url, SERVED, transport=fake.transport)
    )
    clock = [0.0]
    secret = fake.clients["netgpt-chat"]
    login = ClientCredentials(fake.url, "netgpt-chat", secret, transport=fake.transport, clock=lambda: clock[0])
    ollama = ScriptedOllama(
        calls("list_devices", {}),
        says("Keycloak refused NetGPT's login, so I couldn't list the devices."),
        calls("list_devices", {}),
        says("leaf1 and leaf2."),
    )
    async with service.router.lifespan_context(service):
        remote = await RemoteEngine.reach(
            SERVED, login, api_transport=httpx.ASGITransport(service), mcp_transport=httpx2.ASGITransport(service)
        )
        async with remote.tools(display=False, max_answer=0, timeout=30) as client, ollama.client() as http:
            chat = Chat(client, http, "scripted", {"num_ctx": 32768})
            await chat.start()
            # The token is due for renewal, and the issuer no longer takes the chat's secret.
            fake.clients["netgpt-chat"] = "rotated"
            clock[0] += 1000
            await chat.ask("Which devices are there?")
            failed = next(message for message in chat.messages if message.get("tool_name") == "list_devices")
            assert failed["content"].startswith("NetGPT couldn't run list_devices: ")
            assert "refused netgpt-chat's login: Invalid client or Invalid client credentials" in failed["content"]
            # The session outlived it: once the issuer takes the secret again, the next call goes through.
            fake.clients["netgpt-chat"] = secret
            assert await chat.ask("And now?") == "leaf1 and leaf2."
            answered = [message for message in chat.messages if message.get("tool_name") == "list_devices"][-1]
            assert "leaf1" in answered["content"] and "couldn't" not in answered["content"]
