"""
Tests for the engine's API: every route answers with a record the contract names,
only for the token, refuses in the tools' words, and shares devices' answers for a
poll interval while the MCP tools read live. Commands run every time, through the
tools' guard and limits. The API runs in-process through httpx's
ASGI transport, on the fake platform.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx
import pytest
from mcp import Client

from netgpt.api import TABLES, build_api
from netgpt.engine import Engine, SharedReads
from netgpt.history import HISTORY
from netgpt.inventory import Inventory
from netgpt.platforms.base import UnsupportedError
from netgpt.primitives import PingResult
from netgpt.server import build_server
from netgpt.statistics import Poller

from fakes import ChangingPlatform, FakePlatform
from schemas import check, published

TOKEN = "correct-horse-battery-staple"
BEARER = {"Authorization": f"Bearer {TOKEN}"}

# Each route, asked so that it answers on the fake platform, and the record it answers with.
ROUTES: dict[str, tuple[dict[str, Any], str, str]] = {
    "/devices": ({}, "DeviceInfo", "devices"),
    "/topology": ({"layer": "l3"}, "Topology", "one"),
    "/path": ({"source": "198.51.100.11", "destination": "203.0.113.5"}, "ForwardingPath", "one"),
    "/view": ({"focus": "198.51.100.11", "source": "198.51.100.11", "destination": "203.0.113.5"}, "View", "one"),
    "/traffic": ({}, "Traffic", "one"),
    "/chart": ({"port": "leaf1"}, "Chart", "one"),
    "/events": ({}, "Events", "one"),
}
# Each command, with a body it runs on the fake platform, and the record it answers with.
COMMANDS: dict[str, tuple[dict[str, Any], str, str]] = {
    "/show": ({"device": "leaf1", "command": "show version"}, "CommandOutput", "one"),
    "/ping": ({"device": "leaf1", "destination": "192.0.2.1"}, "PingResult", "one"),
    "/ping_sweep": ({"network": "192.0.2.0/29", "device": "leaf1"}, "PingResult", "collection"),
}
READS = "The reads (GET) are devices, topology, path, view, tables/{table}, traffic, chart, events, schema"
# Each table, by its route, and the record its rows are.
TABLE_RECORDS = {
    "lldp_neighbors": "LldpNeighbor", "interfaces": "Interface", "mac_table": "MacEntry", "arp_table": "ArpEntry",
    "routes": "Route", "bgp_sessions": "BgpSession", "ospf_neighbors": "OspfNeighbor", "system": "SystemInfo",
}


class Clock:
    """A clock for the shared reads that moves only when a test moves it."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
async def engine(inventory: Inventory, counter_reads: dict[str, int]) -> Engine:
    """
    An engine on the fake platform whose poller has polled three times, 30 seconds apart.
    It reads no tables while polling, so the tests count only the tables the API reads.
    """
    now = [1000.0]
    poller = Poller(inventory, platforms={"fake": FakePlatform}, interval=30, clock=lambda: now[0], history=False)
    for _ in range(3):
        await poller.poll()
        now[0] += 30
    return Engine(inventory, platforms={"fake": FakePlatform}, statistics=poller)


@pytest.fixture
def clock() -> Clock:
    return Clock()


Open = Callable[..., httpx.AsyncClient]


@pytest.fixture
async def opener(engine: Engine, clock: Clock) -> AsyncIterator[Open]:
    """Opens clients of one API, with whatever headers and cookies a test gives them."""
    app = build_api(engine, TOKEN, SharedReads(30, clock))
    clients: list[httpx.AsyncClient] = []

    def open_client(**options: Any) -> httpx.AsyncClient:
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://netgpt.test", **options)
        clients.append(client)
        return client

    yield open_client
    for client in clients:
        await client.aclose()


@pytest.fixture
def api(opener: Open) -> httpx.AsyncClient:
    """A client holding the token, as a program would."""
    return opener(headers=BEARER)


@pytest.mark.anyio
async def test_every_route_answers_with_a_record_the_contract_names(api: httpx.AsyncClient, opener: Open, engine: Engine) -> None:
    served = {route.path for route in build_api(engine, TOKEN).routes}
    assert served == set(ROUTES) | set(COMMANDS) | {"/tables/{table}", "/schema"}
    for path, (params, record, shape) in ROUTES.items():
        response = await api.get(path, params=params)
        assert response.status_code == 200, f"{path}: {response.text}"
        check(record, response.json(), shape)
    for path, (body, record, shape) in COMMANDS.items():
        response = await api.post(path, json=body)
        assert response.status_code == 200, f"{path}: {response.text}"
        check(record, response.json(), shape)
    assert set(TABLES) == set(TABLE_RECORDS) | {"ospf_interfaces"}
    for table, record in TABLE_RECORDS.items():
        response = await api.get(f"/tables/{table}")
        assert response.status_code == 200, f"{table}: {response.text}"
        # A table NetGPT keeps the history of says what changed lately too: nothing, here, where it keeps none.
        check(record, response.json(), "table" if table in HISTORY else "collection")
    check("OspfInterfaces", (await api.get("/tables/ospf_interfaces")).json())
    assert (await api.get("/schema")).json() == published()


@pytest.mark.anyio
async def test_only_a_request_holding_the_token_is_answered(opener: Open) -> None:
    for refused in (opener(), opener(headers={"Authorization": "Bearer wrong"}), opener(cookies={"netgpt_token": "wrong"})):
        response = await refused.get("/devices")
        assert response.status_code == 401
        check("Refusal", response.json())
        assert "Bearer" in response.json()["error"]
    # A program sends the token as a bearer token; the page's browser sends its cookie.
    assert (await opener(headers=BEARER).get("/devices")).status_code == 200
    assert (await opener(cookies={"netgpt_token": TOKEN}).get("/devices")).status_code == 200


@pytest.mark.anyio
async def test_a_refusal_says_what_the_api_would_answer(api: httpx.AsyncClient) -> None:
    refusals = [
        ("/tables/nope", {}, 400, "The tables are lldp_neighbors, interfaces"),
        ("/topology", {"layer": "l7"}, 400, "layer: Input should be 'l2', 'l3' or 'ospf'."),
        ("/topology", {"layers": "l3"}, 400,
         "layers isn't a parameter here; the route takes plane, layer, network_instance, at, focus"),
        ("/tables/arp_table", {"mac": "core1"}, 400, "'core1' isn't part of a MAC address."),
        ("/tables/bgp_sessions", {"mac": "8da3"}, 400, "mac isn't a parameter here; the route takes device, at."),
        ("/devices", {"device": "leaf1"}, 400, "the route takes no parameters"),
        ("/view", {"focus": "leaf9"}, 400, "'leaf9'"),
        ("/view", {"source": "198.51.100.11"}, 400, "A path needs both a source and a destination."),
        ("/path", {"source": "nowhere", "destination": "203.0.113.5"}, 400, "'nowhere'"),
        ("/path", {"source": "198.51.100.11"}, 400, "destination: Field required."),
        ("/chart", {"port": "leaf9:ethernet-1/1"}, 400, "leaf1:ethernet-1/1"),
        ("/nowhere", {}, 404, f"{READS}; the commands (POST) are show, ping, ping_sweep."),
        ("/show", {}, 405, "it answers POST"),
    ]
    for path, params, status, says in refusals:
        response = await api.get(path, params=params)
        assert (response.status_code, says in response.json()["error"]) == (status, True), (path, params, response.text)
        check("Refusal", response.json())
    posted = await api.post("/devices")
    assert posted.status_code == 405 and "it answers GET" in posted.json()["error"]


@pytest.mark.anyio
async def test_the_tables_take_the_tools_filters_and_topology_its_focus(nexus: Engine) -> None:
    transport = httpx.ASGITransport(app=build_api(nexus, TOKEN))
    async with httpx.AsyncClient(transport=transport, base_url="http://netgpt.test", headers=BEARER) as api:
        macs = await api.get("/tables/mac_table", params={"vlan": ["80", "20"], "interface": "Eth1/32"})
        routes = await api.get("/tables/routes", params={"device": "core1", "destination": "198.18.12.9"})
        around = await api.get("/topology", params={"focus": "198.18.9.20"})
    assert [item["mac"] for item in macs.json()["items"]] == ["0200.0000.0022", "0200.0000.0023"]
    assert [item["prefix"] for item in routes.json()["items"]] == ["198.18.12.0/24"]
    assert {node["id"] for node in around.json()["nodes"]} == {"198.18.9.20", "core1.example.net"}
    check("Topology", around.json())


@pytest.mark.anyio
async def test_a_device_s_answer_is_shared_until_it_is_a_poll_old(
    api: httpx.AsyncClient, clock: Clock, table_reads: list[tuple[str, str]]
) -> None:
    first = await api.get("/topology")
    read = len(table_reads)
    assert read and first.headers["age"] == "0"
    clock.now += 10
    again = await api.get("/topology")
    assert (len(table_reads), again.headers["age"], again.json()) == (read, "10", first.json())
    # A path reads the same tables, and only the routes are new.
    await api.get("/path", params={"source": "198.51.100.11", "destination": "203.0.113.5"})
    assert {table for _, table in table_reads[read:]} == {"routes"}
    clock.now += 21
    late = await api.get("/topology")
    assert len(table_reads) > read and late.headers["age"] == "0"


@pytest.mark.anyio
async def test_requests_that_arrive_together_wait_for_one_read(
    api: httpx.AsyncClient, table_reads: list[tuple[str, str]]
) -> None:
    await asyncio.gather(*(api.get("/topology") for _ in range(4)))
    assert table_reads.count(("leaf1", "lldp_neighbors")) == 1


@pytest.mark.anyio
async def test_a_failed_device_is_not_asked_again_on_every_request(
    api: httpx.AsyncClient, table_reads: list[tuple[str, str]]
) -> None:
    for _ in range(3):
        topology = (await api.get("/topology")).json()
    assert "broken" in {error["device"] for error in topology["errors"]}
    assert table_reads.count(("broken", "lldp_neighbors")) == 1


@pytest.mark.anyio
async def test_no_cache_reads_every_device_again(
    api: httpx.AsyncClient, clock: Clock, table_reads: list[tuple[str, str]]
) -> None:
    await api.get("/topology")
    clock.now += 10
    live = await api.get("/topology", headers={"Cache-Control": "no-cache"})
    assert (table_reads.count(("leaf1", "lldp_neighbors")), live.headers["age"]) == (2, "0")


@pytest.mark.anyio
async def test_the_mcp_tools_read_live_while_the_api_shares(
    api: httpx.AsyncClient, engine: Engine, table_reads: list[tuple[str, str]]
) -> None:
    await api.get("/topology")
    async with Client(build_server(engine)) as client:
        await client.call_tool("topology", {})
        await client.call_tool("topology", {})
    await api.get("/topology")
    # Once for the API, which shared it with its second request, and twice for the model.
    assert table_reads.count(("leaf1", "lldp_neighbors")) == 3


@pytest.mark.anyio
async def test_an_engine_that_doesn_t_poll_serves_no_traffic_or_charts(inventory: Inventory) -> None:
    app = build_api(Engine(inventory, platforms={"fake": FakePlatform}), TOKEN)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://netgpt.test", headers=BEARER) as api:
        for path in ("/traffic", "/chart"):
            response = await api.get(path)
            assert response.status_code == 404
            assert "The reads (GET) are devices, topology, path, view, tables/{table}, schema;" in response.json()["error"]
        assert (await api.get("/devices")).status_code == 200


@pytest.mark.anyio
async def test_a_command_runs_every_time_it_is_sent(api: httpx.AsyncClient, commands_run: list[str]) -> None:
    for _ in range(2):
        shown = await api.post("/show", json={"device": "leaf1", "command": "show version"})
        assert shown.json()["output"] == "leaf1: ran show version"
    # Never from a shared answer: a command is something an engineer does, now.
    assert commands_run == ["show version", "show version"]


@pytest.mark.anyio
async def test_a_command_is_refused_before_it_reaches_a_device(api: httpx.AsyncClient, commands_run: list[str]) -> None:
    FakePlatform.pings = []
    refusals = [
        ("/show", {"device": "leaf1", "command": "info > /tmp/exfil"}, ">"),
        ("/show", {"device": "leaf9", "command": "show version"}, "leaf9"),
        ("/show", {"device": "leaf1"}, "command: Field required."),
        ("/show", {"device": "leaf1", "command": "show version", "commands": "x"}, "the route takes device, command."),
        ("/ping_sweep", {"network": "10.20.48.0/24", "device": "leaf1"}, "outside the inventory's sweep networks"),
        ("/ping_sweep", {"network": "198.18.0.0/21"}, "the limit is 1024"),
        ("/ping_sweep", {"network": "not a network"}, "Expected 4 octets in 'not a network'"),
        ("/ping", {"device": "leaf1", "destination": "192.0.2.1", "count": 0}, "count: Input should be greater than or equal to 1"),
    ]
    for path, body, says in refusals:
        response = await api.post(path, json=body)
        assert (response.status_code, says in response.json()["error"]) == (400, True), (path, body, response.text)
        check("Refusal", response.json())
    form = await api.post("/show", data={"device": "leaf1", "command": "show version"})
    assert form.status_code == 400 and "Content-Type: application/json" in form.json()["error"]
    garbled = await api.post("/show", content=b"{not json", headers={"Content-Type": "application/json"})
    assert garbled.status_code == 400 and "isn't JSON" in garbled.json()["error"]
    assert (commands_run, FakePlatform.pings) == ([], [])


@pytest.mark.anyio
async def test_a_device_that_fails_a_command_is_a_bad_gateway_and_one_that_can_t_run_it_is_not_implemented(
    opener: Open, inventory: Inventory
) -> None:
    api = opener(headers=BEARER)
    failed = await api.post("/ping", json={"device": "broken", "destination": "192.0.2.1"})
    assert failed.status_code == 502 and "connection refused" in failed.json()["error"]

    class Unpinging(FakePlatform):
        async def ping(self, destination: str, count: int, network_instance: str) -> PingResult:
            raise UnsupportedError("This platform can't ping yet.")

    app = build_api(Engine(inventory, platforms={"fake": Unpinging}), TOKEN)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://netgpt.test", headers=BEARER) as other:
        unsupported = await other.post("/ping", json={"device": "leaf1", "destination": "192.0.2.1"})
    assert unsupported.status_code == 501 and "can't ping yet" in unsupported.json()["error"]


@pytest.mark.anyio
async def test_a_command_needs_the_token_too(opener: Open, commands_run: list[str]) -> None:
    response = await opener().post("/show", json={"device": "leaf1", "command": "show version"})
    assert response.status_code == 401 and commands_run == []


async def changed_api(inventory: Inventory) -> httpx.AsyncClient:
    """
    A client of the API on an engine whose poller read the changing platform at 1000 (00:16:40 UTC), before leaf1's
    OSPF neighbor went and its default route moved, and at 1030, after. Its clock stays at 1030.
    """
    ChangingPlatform.changed = False
    now = [1000.0]
    poller = Poller(inventory, platforms={"fake": ChangingPlatform}, interval=30, clock=lambda: now[0])
    await poller.poll()
    ChangingPlatform.changed, now[0] = True, 1030.0
    await poller.poll()
    app = build_api(Engine(inventory, platforms={"fake": ChangingPlatform}, statistics=poller), TOKEN)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://netgpt.test", headers=BEARER)


@pytest.mark.anyio
async def test_changes_answers_with_what_changed_where_the_poller_keeps_history(
    api: httpx.AsyncClient, inventory: Inventory, counter_reads: dict[str, int]
) -> None:
    async with await changed_api(inventory) as client:
        found = await client.get("/changes", params={"device": "leaf1", "minutes": 10})
        neighbors = await client.get("/tables/ospf_neighbors")
        refused = await client.get("/changes", params={"table": "arp_table"})
    assert found.status_code == 200, found.text
    check("Changes", found.json())
    assert [(change["table"], change["kind"], change["earliest"], change["latest"]) for change in found.json()["changes"]] == [
        ("ospf_neighbors", "removed", 1000, 1030),
        ("routes", "changed", 1000, 1030),
    ]
    check("OspfNeighbor", neighbors.json(), "table")
    assert len(neighbors.json()["changes"]) == 1
    assert refused.status_code == 400 and "not of arp_table" in refused.json()["error"]
    # The fixture's poller keeps no history, so its API has no route for it, as its MCP server has no tool.
    assert (await api.get("/changes")).status_code == 404


@pytest.mark.anyio
async def test_the_reads_answer_as_the_network_was_at_a_moment_where_the_poller_keeps_history(
    api: httpx.AsyncClient, inventory: Inventory, counter_reads: dict[str, int]
) -> None:
    async with await changed_api(inventory) as client:
        neighbors = await client.get("/tables/ospf_neighbors", params={"at": "00:16:40"})
        view = await client.get("/view", params={"layer": "l3", "at": "30 seconds ago"})
        path = await client.get("/path", params={"source": "leaf1", "destination": "203.0.113.5", "at": "00:16:40"})
        arp = await client.get("/tables/arp_table", params={"at": "00:16:40"})
        unreadable = await client.get("/topology", params={"at": "yesterday"})
    check("OspfNeighbor", neighbors.json(), "table")
    assert [item["router_id"] for item in neighbors.json()["items"]] == ["10.0.0.2"]
    check("View", view.json())
    assert view.json()["at"] == 1000
    check("ForwardingPath", path.json())
    assert path.json()["outcome"] == "left_inventory"
    assert arp.status_code == 400 and "no history of ARP and MAC tables" in arp.json()["error"]
    assert unreadable.status_code == 400 and "'yesterday' isn't a moment NetGPT can read" in unreadable.json()["error"]
    # The fixture's poller keeps no history, so a moment is refused, saying why.
    refused = await api.get("/topology", params={"at": "5 minutes ago"})
    assert refused.status_code == 400 and "keeps no history of the tables" in refused.json()["error"]
    # Now, the view has no moment.
    assert (await api.get("/view")).json()["at"] is None
