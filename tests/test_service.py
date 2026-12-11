"""
Tests for netgpt-engine's service: the engine's API at /api/v1 and its MCP tools at
/mcp, for the token or an issuer's access tokens, with the engine polling for as
long as the service runs.
Starlette's TestClient runs the service's lifespan, as uvicorn would; the MCP tests
run it themselves, and talk to /mcp through the MCP SDK's own HTTP client.
"""

from __future__ import annotations

import argparse
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from starlette.applications import Starlette
from starlette.testclient import TestClient

from netgpt.api import COOKIE
from netgpt.auth import Issuer
from netgpt.engine import Engine
from netgpt.inventory import Inventory
from netgpt.server import ANSWER_HEADER, INSTRUCTIONS
from netgpt.service import DISPLAY_PATH, MCP_PATH, RESOURCE_METADATA, build_service, listen_address
from netgpt.statistics import Poller

from fakes import FakeIssuer, FakePlatform

TOKEN = "correct-horse-battery-staple"
BEARER = {"Authorization": f"Bearer {TOKEN}"}
# Where the tests pretend the service listens: on loopback, as it does by default.
SERVED = "http://127.0.0.1:8081"
TOOLS_LIST = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
MCP_ACCEPT = {"Accept": "application/json, text/event-stream"}


@asynccontextmanager
async def mcp_client(service: Starlette, headers: dict[str, str] = BEARER, path: str = MCP_PATH) -> AsyncIterator[Client]:
    """An MCP client of the service's tools at path over streamable HTTP, with the service running."""
    async with service.router.lifespan_context(service):
        http = httpx2.AsyncClient(transport=httpx2.ASGITransport(service), base_url=SERVED, headers=headers)
        async with http, Client(streamable_http_client(f"{SERVED}{path}", http_client=http)) as client:
            yield client


def test_the_service_serves_the_api_and_polls_for_as_long_as_it_runs(inventory: Inventory, counter_reads: dict[str, int]) -> None:
    poller = Poller(inventory, platforms={"fake": FakePlatform}, interval=0.02)
    service = build_service(Engine(inventory, platforms={"fake": FakePlatform}, statistics=poller), TOKEN)
    with TestClient(service) as client:
        devices = client.get("/api/v1/devices", headers=BEARER)
        assert devices.status_code == 200 and [device["name"] for device in devices.json()["items"]][:2] == ["leaf1", "leaf2"]
        # No client of any other kind is connected: the service itself keeps the engine polling.
        time.sleep(0.2)
        assert counter_reads["leaf1"] >= 3
        traffic = client.get("/api/v1/traffic", headers=BEARER).json()
        polled = {(port["device"], port["interface"]) for port in traffic["ports"]}
        assert polled == {("leaf1", "ethernet-1/1"), ("leaf2", "ethernet-1/1")}
    reads = counter_reads["leaf1"]
    time.sleep(0.1)
    assert counter_reads["leaf1"] == reads


def test_the_service_answers_nothing_without_the_token(inventory: Inventory) -> None:
    with TestClient(build_service(Engine(inventory, platforms={"fake": FakePlatform}), TOKEN)) as client:
        assert client.get("/api/v1/devices").status_code == 401
        assert client.get("/api/v1/devices", headers={"Authorization": "Bearer guess"}).status_code == 401


@pytest.mark.anyio
async def test_the_service_serves_the_mcp_tools_to_a_client_holding_the_token(inventory: Inventory) -> None:
    poller = Poller(inventory, platforms={"fake": FakePlatform}, interval=30)
    service = build_service(Engine(inventory, platforms={"fake": FakePlatform}, statistics=poller), TOKEN)
    async with mcp_client(service) as client:
        assert client.instructions is not None and client.instructions.startswith(INSTRUCTIONS)
        offered = {tool.name for tool in (await client.list_tools()).tools}
        # The engine polls, so the counters' tool is offered; no client of the service can draw, so display isn't.
        assert {"list_devices", "topology", "show", "interface_traffic"} <= offered and "display" not in offered
        devices = await client.call_tool("list_devices", {})
        assert not devices.is_error
        assert [device["name"] for device in devices.structured_content["result"]][:2] == ["leaf1", "leaf2"]


@pytest.mark.anyio
async def test_the_mcp_tools_read_devices_live_where_the_api_shares_their_answers(
    inventory: Inventory, table_reads: list[tuple[str, str]]
) -> None:
    service = build_service(Engine(inventory, platforms={"fake": FakePlatform}), TOKEN)
    async with mcp_client(service) as client:
        api = httpx2.AsyncClient(transport=httpx2.ASGITransport(service), base_url=SERVED, headers=BEARER)
        async with api:
            for _ in range(2):
                assert (await api.get("/api/v1/tables/routes")).status_code == 200
        shared = len(table_reads)
        for _ in range(2):
            assert not (await client.call_tool("routes", {})).is_error
        # A model troubleshooting needs what changed a second ago: each call reads every device again.
        assert len(table_reads) == 3 * shared


@pytest.mark.anyio
async def test_a_client_that_can_draw_gets_display_and_chart_at_their_own_endpoint(inventory: Inventory) -> None:
    poller = Poller(inventory, platforms={"fake": FakePlatform}, interval=30)
    service = build_service(Engine(inventory, platforms={"fake": FakePlatform}, statistics=poller), TOKEN)
    async with mcp_client(service, path=DISPLAY_PATH) as client:
        offered = {tool.name for tool in (await client.list_tools()).tools}
        assert {"display", "chart", "interface_traffic", "topology"} <= offered


@pytest.mark.anyio
async def test_a_client_asks_for_the_answer_limit_its_model_can_take(inventory: Inventory) -> None:
    service = build_service(Engine(inventory, platforms={"fake": FakePlatform}), TOKEN)
    async with mcp_client(service, {**BEARER, ANSWER_HEADER: "5"}) as client:
        refused = await client.call_tool("lldp_neighbors", {})
        assert refused.is_error and "more than the 5 one answer may have here" in refused.content[0].text
    # The service's own limit is far above that, for a client that doesn't say.
    async with mcp_client(build_service(Engine(inventory, platforms={"fake": FakePlatform}), TOKEN)) as client:
        assert not (await client.call_tool("lldp_neighbors", {})).is_error


def test_an_answer_limit_that_isnt_a_whole_number_is_refused_before_the_tools_see_it(inventory: Inventory) -> None:
    with TestClient(build_service(Engine(inventory, platforms={"fake": FakePlatform}), TOKEN), base_url=SERVED) as client:
        for path in (MCP_PATH, DISPLAY_PATH):
            refused = client.post(path, json=TOOLS_LIST, headers={**MCP_ACCEPT, **BEARER, ANSWER_HEADER: "lots"})
            assert refused.status_code == 400 and ANSWER_HEADER in refused.json()["error"]["message"]


def test_the_mcp_tools_answer_nothing_without_the_token_as_a_bearer_token(inventory: Inventory) -> None:
    with TestClient(build_service(Engine(inventory, platforms={"fake": FakePlatform}), TOKEN), base_url=SERVED) as client:
        for headers, cookies in (({}, {}), ({"Authorization": "Bearer guess"}, {}), ({}, {COOKIE: TOKEN})):
            client.cookies = cookies
            for path in (MCP_PATH, DISPLAY_PATH):
                refused = client.post(path, json=TOOLS_LIST, headers={**MCP_ACCEPT, **headers})
                assert refused.status_code == 401 and refused.headers["www-authenticate"] == "Bearer"
        # The page's cookie was sent: the API takes it.
        assert client.get("/api/v1/devices").status_code == 200
        client.cookies = {}
        assert client.post("/mcp", json=TOOLS_LIST, headers={**MCP_ACCEPT, **BEARER}).status_code == 200


@pytest.mark.anyio
async def test_an_engine_with_an_issuer_takes_its_access_tokens_on_the_api_and_the_tools(inventory: Inventory) -> None:
    fake = FakeIssuer(audience=SERVED)

    def service() -> Starlette:
        """The engine's service with no token of its own, for the issuer's tokens; one for each time it runs."""
        issuer = Issuer(fake.url, SERVED, transport=fake.transport)
        return build_service(Engine(inventory, platforms={"fake": FakePlatform}), None, issuer=issuer)

    bearer = {"Authorization": f"Bearer {fake.mint()}"}
    with TestClient(service(), base_url=SERVED) as client:
        assert client.get("/api/v1/devices", headers=bearer).status_code == 200
        # With no token of its own, the engine takes none: not one made up, and not a cookie.
        client.cookies = {COOKIE: TOKEN}
        assert client.get("/api/v1/devices", headers=BEARER).status_code == 401
        assert client.get("/api/v1/devices").status_code == 401
        client.cookies = {}
        expired = client.get("/api/v1/devices", headers={"Authorization": f"Bearer {fake.mint(exp=1_000_000_000)}"})
        assert expired.status_code == 401 and expired.json()["error"].startswith("The token has expired")
        for path in (MCP_PATH, DISPLAY_PATH):
            refused = client.post(path, json=TOOLS_LIST, headers=MCP_ACCEPT)
            assert refused.status_code == 401
            assert refused.headers["www-authenticate"] == (
                f'Bearer resource_metadata="{SERVED}{RESOURCE_METADATA}{path}", scope="netgpt-engine"'
            )
            # In MCP's terms, so a client says why its call failed.
            assert refused.json() == {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32001, "message": f"Send an access token from {fake.url}: Authorization: Bearer <token>."},
            }
    for path in (MCP_PATH, DISPLAY_PATH):
        async with mcp_client(service(), bearer, path) as tools:
            assert "list_devices" in {tool.name for tool in (await tools.list_tools()).tools}


def test_each_of_the_tools_endpoints_says_where_an_mcp_client_logs_in(inventory: Inventory) -> None:
    fake = FakeIssuer(audience=SERVED)
    issuer = Issuer(fake.url, SERVED, transport=fake.transport)
    service = build_service(Engine(inventory, platforms={"fake": FakePlatform}), None, issuer=issuer)
    with TestClient(service, base_url=SERVED) as client:
        for path in (MCP_PATH, DISPLAY_PATH):
            # Public: a client reads it before it has logged in.
            metadata = client.get(f"{RESOURCE_METADATA}{path}")
            assert metadata.status_code == 200
            assert metadata.json() == {
                "resource": f"{SERVED}{path}",
                "authorization_servers": [fake.url],
                "bearer_methods_supported": ["header"],
                "resource_name": "NetGPT",
                # A client asks for this scope alone, rather than every one the issuer has.
                "scopes_supported": ["netgpt-engine"],
            }
            # A token sent and refused says so, so the client asks for a new one.
            stale = {**MCP_ACCEPT, "Authorization": f"Bearer {fake.mint(exp=1_000_000_000)}"}
            expired = client.post(path, json=TOOLS_LIST, headers=stale)
            assert expired.headers["www-authenticate"].endswith(', error="invalid_token"')
    # An engine with no issuer has nowhere to send a client, and says nothing about one.
    with TestClient(build_service(Engine(inventory, platforms={"fake": FakePlatform}), TOKEN), base_url=SERVED) as client:
        assert client.get(f"{RESOURCE_METADATA}{MCP_PATH}").status_code == 404
        assert client.post(MCP_PATH, json=TOOLS_LIST, headers=MCP_ACCEPT).headers["www-authenticate"] == "Bearer"


def test_an_engine_whose_issuer_cant_be_reached_answers_503(inventory: Inventory) -> None:
    fake = FakeIssuer(audience=SERVED)

    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Connection refused")

    issuer = Issuer(fake.url, SERVED, transport=httpx.MockTransport(down))
    with TestClient(build_service(Engine(inventory, platforms={"fake": FakePlatform}), TOKEN, issuer=issuer)) as client:
        unreachable = client.get("/api/v1/devices", headers={"Authorization": f"Bearer {fake.mint()}"})
        assert unreachable.status_code == 503 and "can't reach the issuer" in unreachable.json()["error"]
        # The engine's own token doesn't need the issuer.
        assert client.get("/api/v1/devices", headers=BEARER).status_code == 200


def test_on_loopback_the_mcp_tools_refuse_a_request_naming_another_host(inventory: Inventory) -> None:
    # A page whose name is rebound to 127.0.0.1 still sends its own name as the host.
    with TestClient(build_service(Engine(inventory, platforms={"fake": FakePlatform}), TOKEN), base_url=SERVED) as client:
        rebound = client.post("/mcp", json=TOOLS_LIST, headers={**MCP_ACCEPT, **BEARER, "Host": "attacker.example"})
        assert rebound.status_code == 421


def test_an_address_to_listen_on_is_on_loopback_unless_it_names_a_host() -> None:
    assert listen_address("8081") == ("127.0.0.1", 8081)
    assert listen_address("192.0.2.10:8081") == ("192.0.2.10", 8081)
    assert listen_address("[::1]:8081") == ("::1", 8081)
    for wrong in ("host", "host:http", "8081:", "0", "65536"):
        with pytest.raises(argparse.ArgumentTypeError):
            listen_address(wrong)
