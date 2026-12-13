"""
Tests for the MCP server, driven through an in-process MCP client against the
fake platform in conftest.py, so the protocol layer is exercised without any
devices.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from mcp import Client

from netgpt.engine import Engine
from netgpt.inventory import Inventory, InventoryError
from netgpt.platforms import PlatformError
from netgpt.primitives import PingResult
from netgpt.server import ANSWER_HEADER, asked_limit, build_server
from netgpt.statistics import Poller

from fakes import ChangingPlatform, FakePlatform


@pytest.mark.anyio
async def test_every_tool_is_annotated_read_only(client: Client) -> None:
    async with client:
        tools = (await client.list_tools()).tools
    assert {tool.name for tool in tools} == {
        "list_devices", "show", "lldp_neighbors", "interfaces", "mac_table", "arp_table", "routes", "bgp_sessions",
        "ospf_neighbors", "ospf_interfaces", "topology", "forwarding_path", "ping", "ping_sweep",
    }
    assert all(tool.annotations and tool.annotations.read_only_hint for tool in tools)


@pytest.mark.anyio
async def test_list_devices_never_exposes_credentials(client: Client) -> None:
    async with client:
        result = await client.call_tool("list_devices", {})
    text = str(result.structured_content)
    assert "leaf1" in text and "NotARealPassword" not in text and "admin" not in text


@pytest.mark.anyio
async def test_show_runs_allowed_command(client: Client) -> None:
    async with client:
        result = await client.call_tool("show", {"device": "leaf1", "command": "show version"})
    assert not result.is_error
    assert result.structured_content["output"] == "leaf1: ran show version"


@pytest.mark.anyio
async def test_show_refuses_write_and_explains(client: Client, commands_run: list[str]) -> None:
    async with client:
        result = await client.call_tool("show", {"device": "leaf1", "command": "info > /tmp/exfil"})
    assert result.is_error
    assert "'>' is not allowed" in result.content[0].text
    assert commands_run == []


@pytest.mark.anyio
async def test_show_refuses_hosts_outside_inventory(client: Client) -> None:
    async with client:
        result = await client.call_tool("show", {"device": "10.0.0.1", "command": "show version"})
    assert result.is_error
    assert "Unknown device '10.0.0.1'" in result.content[0].text


@pytest.mark.anyio
async def test_collection_keeps_results_when_some_devices_fail(client: Client) -> None:
    async with client:
        result = await client.call_tool("lldp_neighbors", {})
    assert not result.is_error
    content = result.structured_content
    assert sorted(item["device"] for item in content["items"]) == ["leaf1", "leaf2"]
    errors = {error["device"]: error["error"] for error in content["errors"]}
    assert set(errors) == {"broken", "mystery"}
    assert "connection refused" in errors["broken"]
    assert "supported platforms: fake" in errors["mystery"]


@pytest.mark.anyio
async def test_one_device_name_is_accepted_where_a_list_is_expected(client: Client) -> None:
    async with client:
        result = await client.call_tool("lldp_neighbors", {"devices": "leaf1"})
    assert not result.is_error
    assert [item["device"] for item in result.structured_content["items"]] == ["leaf1"]


@pytest.mark.anyio
async def test_every_table_tool_says_one_call_covers_every_device(client: Client) -> None:
    async with client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
    for name in ("lldp_neighbors", "interfaces", "mac_table", "arp_table", "routes"):
        assert "One call covers every device" in tools[name].description
        assert "all in this one call" in tools[name].input_schema["properties"]["devices"]["description"]


@pytest.mark.anyio
async def test_a_polling_server_offers_interface_traffic_and_answers_from_its_samples(
    inventory: Inventory, counter_reads: dict[str, int]
) -> None:
    now = [1000.0]
    poller = Poller(inventory, platforms={"fake": FakePlatform}, interval=30, clock=lambda: now[0])
    async with Client(build_server(Engine(inventory, platforms={"fake": FakePlatform}, statistics=poller))) as client:
        assert "polls every 30 seconds" in (client.instructions or "")
        # Polls of our own, 30 seconds apart, rather than waiting for the server's.
        await poller.poll()
        now[0] += 30
        await poller.poll()
        result = await client.call_tool("interface_traffic", {"devices": ["leaf1", "broken"]})
    items, errors = result.structured_content["items"], result.structured_content["errors"]
    assert [(item["device"], item["interface"], item["in_mbps"], item["in_percent"]) for item in items] == [
        ("leaf1", "ethernet-1/1", 10.0, 1.0)
    ]
    assert errors == [{"device": "broken", "error": "broken: connection refused"}]


@pytest.mark.anyio
async def test_only_a_page_that_can_draw_and_a_server_that_polls_offer_chart(inventory: Inventory, counter_reads: dict[str, int]) -> None:
    def poller() -> Poller:
        return Poller(inventory, platforms={"fake": FakePlatform}, interval=30)

    for display, statistics, offered in [(True, poller(), True), (True, None, False), (False, poller(), False)]:
        engine = Engine(inventory, platforms={"fake": FakePlatform}, statistics=statistics)
        async with Client(build_server(engine, display=display)) as client:
            assert ("chart" in {tool.name for tool in (await client.list_tools()).tools}) is offered


@pytest.mark.anyio
async def test_a_chart_of_a_link_is_of_the_port_lldp_says_is_on_it(inventory: Inventory, counter_reads: dict[str, int]) -> None:
    poller = Poller(inventory, platforms={"fake": FakePlatform}, interval=30)
    engine = Engine(inventory, platforms={"fake": FakePlatform}, statistics=poller)
    async with Client(build_server(engine, display=True)) as client:
        # The fake platform cables ethernet-1/49 to spine1, but has counters only for ethernet-1/1.
        result = await client.call_tool("chart", {"title": "Uplink", "ports": ["spine1--leaf1"]})
    assert result.is_error and "No polled port is called 'leaf1:ethernet-1/49'" in result.content[0].text


@pytest.mark.anyio
async def test_unsupported_query_is_reported_per_device(client: Client) -> None:
    async with client:
        result = await client.call_tool("mac_table", {"devices": ["leaf1"]})
    assert result.structured_content["errors"][0]["error"] == "fake does not support MAC tables yet."


@pytest.mark.anyio
async def test_ping_sweep_refuses_before_sending_anything(client: Client) -> None:
    async with client:
        outside = await client.call_tool("ping_sweep", {"network": "10.20.48.0/24"})
        too_big = await client.call_tool("ping_sweep", {"network": "198.18.0.0/21"})
    assert outside.is_error and "outside the inventory's sweep networks" in outside.content[0].text
    assert too_big.is_error and "the limit is 1024" in too_big.content[0].text


@pytest.mark.anyio
async def test_a_sweep_from_a_device_returns_what_answered_there(client: Client) -> None:
    FakePlatform.pings = []
    async with client:
        result = await client.call_tool("ping_sweep", {"network": "192.0.2.0/29", "device": "leaf1", "network_instance": "blue"})
    answered = [(ping["source"], ping["destination"]) for ping in result.structured_content["result"]]
    assert answered == [("leaf1", "192.0.2.1"), ("leaf1", "192.0.2.2")]
    # Every host address, once each (a device's pings are slow), inside the network instance asked for.
    assert sorted(FakePlatform.pings) == [("leaf1", f"192.0.2.{n}", 1, "blue") for n in range(1, 7)]


@pytest.mark.anyio
async def test_a_device_sweep_keeps_to_the_sweep_networks_and_a_smaller_limit(client: Client) -> None:
    async with client:
        outside = await client.call_tool("ping_sweep", {"network": "10.20.48.0/24", "device": "leaf1"})
        too_big = await client.call_tool("ping_sweep", {"network": "198.18.0.0/23", "device": "leaf1"})
        broken = await client.call_tool("ping_sweep", {"network": "192.0.2.0/29", "device": "broken"})
    assert outside.is_error and "outside the inventory's sweep networks" in outside.content[0].text
    assert too_big.is_error and "the limit from a device is 256" in too_big.content[0].text
    assert broken.is_error and "connection refused" in broken.content[0].text


@pytest.mark.anyio
async def test_a_ping_that_fails_is_tried_once_more(inventory: Inventory) -> None:
    class Flaky(FakePlatform):
        failures: dict[str, int] = {}

        async def ping(self, destination: str, count: int, network_instance: str) -> PingResult:
            if Flaky.failures.get(destination, 0) > 0:
                Flaky.failures[destination] -= 1
                raise PlatformError(f"{self.device.name}: JSON-RPC session limit reached")
            return await super().ping(destination, count, network_instance)

    device = inventory.get("leaf1")
    Flaky.failures = {"192.0.2.2": 1}
    async with Flaky(device, inventory.credentials_for(device)) as platform:
        results = await platform.ping_sweep(["192.0.2.1", "192.0.2.2", "192.0.2.3"], 1, "default")
    assert [result.received for result in results] == [1, 1, 0]
    Flaky.failures = {"192.0.2.2": 2}
    async with Flaky(device, inventory.credentials_for(device)) as platform:
        with pytest.raises(PlatformError, match="session limit"):
            await platform.ping_sweep(["192.0.2.1", "192.0.2.2", "192.0.2.3"], 1, "default")


def test_world_readable_password_file_is_refused(tmp_path: Path) -> None:
    password_file = tmp_path / "password"
    password_file.write_text("secret")
    password_file.chmod(0o644)
    inventory = Inventory.model_validate(
        {
            "credentials": {"lab": {"username": "admin", "password_file": str(password_file)}},
            "devices": [{"name": "leaf1", "host": "192.0.2.21", "platform": "fake", "credentials": "lab"}],
        }
    )
    with pytest.raises(InventoryError, match="chmod 600"):
        inventory.credentials_for(inventory.get("leaf1")).password()


@pytest.mark.anyio
async def test_topology_merges_every_device_and_reports_the_failures(client: Client) -> None:
    async with client:
        result = await client.call_tool("topology", {})
    graph = result.structured_content
    assert [(node["id"], node["kind"]) for node in graph["nodes"]] == [
        ("leaf1", "device"), ("leaf2", "device"), ("broken", "device"), ("mystery", "device"),
        ("spine1", "neighbor"), ("198.51.100.11", "host"), ("198.51.100.12", "host"),
    ]
    assert {error["device"] for error in graph["errors"]} == {"broken", "mystery"}
    # One error per device, though both of its queries failed.
    assert len(graph["errors"]) == 2


@pytest.mark.anyio
async def test_display_is_only_offered_to_a_client_that_can_draw(inventory: Inventory) -> None:
    async with Client(build_server(Engine(inventory, platforms={"fake": FakePlatform}), display=True)) as client:
        assert "display" in {tool.name for tool in (await client.list_tools()).tools}
        assert "map of the network" in (client.instructions or "")
        result = await client.call_tool("display", {"title": "leaf1's host", "focus": "198.51.100.11"})
        # gemma4:e4b once sent highlight as an object keyed by the names it meant.
        keyed = await client.call_tool("display", {"title": "Uplink", "highlight": {"leaf1--spine1": []}})
        refused = await client.call_tool("display", {"title": "Nope", "focus": ["leaf9"]})
    assert not result.is_error
    # The model reads a summary; the drawing goes to the page as structured content.
    assert result.content[0].text.startswith('The user now sees "leaf1\'s host"')
    view = result.structured_content
    assert view["emphasis"]["198.51.100.11"] == "focus" and view["emphasis"]["leaf1"] == "near"
    assert view["emphasis"]["leaf2"] == "context"
    assert refused.is_error and "'leaf9'" in refused.content[0].text
    assert keyed.structured_content["highlight"] == ["leaf1", "leaf1:ethernet-1/49--spine1", "spine1"]


@pytest.mark.anyio
async def test_forwarding_path_follows_routes_until_the_packet_leaves_the_inventory(client: Client) -> None:
    async with client:
        result = await client.call_tool("forwarding_path", {"source": "198.51.100.11", "destination": "203.0.113.5"})
        refused = await client.call_tool("forwarding_path", {"source": "nowhere", "destination": "203.0.113.5"})
    path = result.structured_content
    # leaf1's default route resolves through its /31 to ethernet-1/49, cabled to spine1, which NetGPT can't query.
    assert (path["outcome"], path["nodes"]) == ("left_inventory", ["198.51.100.11", "leaf1", "spine1"])
    assert path["hops"][1]["interfaces"] == ["ethernet-1/49.0"]
    assert refused.is_error and "'nowhere'" in refused.content[0].text


@pytest.mark.anyio
async def test_display_traces_a_path_and_marks_where_it_is_lost(inventory: Inventory) -> None:
    async with Client(build_server(Engine(inventory, platforms={"fake": FakePlatform}), display=True)) as client:
        result = await client.call_tool(
            "display", {"title": "Out of leaf1", "path": {"source": "198.51.100.11", "destination": "203.0.113.5"}}
        )
        # gemma4:e4b sometimes gives the two ends as a list.
        listed = await client.call_tool("display", {"title": "Out of leaf1", "path": ["198.51.100.11", "203.0.113.5"]})
        lopsided = await client.call_tool("display", {"title": "Hmm", "path": ["198.51.100.11"]})
    view = result.structured_content
    assert view["trouble"] == ["spine1"] and view["path"]["outcome"] == "left_inventory"
    assert set(view["highlight"]) >= {"198.51.100.11", "leaf1", "spine1"}
    assert view["notes"]["leaf1"] == "static 0.0.0.0/0"
    assert "Forwarding path, left_inventory:" in result.content[0].text
    assert listed.structured_content["path"] == view["path"]
    assert lopsided.is_error and "path" in lopsided.content[0].text



@pytest.mark.anyio
async def test_a_table_too_big_for_one_answer_is_refused_with_what_it_holds_and_how_to_ask_for_less(nexus: Engine) -> None:
    async with Client(build_server(nexus, max_answer=500)) as client:
        refused = await client.call_tool("mac_table", {})
        narrowed = await client.call_tool("mac_table", {"mac": "0200.0000.0043"})
    assert refused.is_error
    text = refused.content[0].text
    assert "tokens, more than the 500 one answer may have here, so none of it was sent." in text
    assert "It holds 16 MAC entries: core1.example.net 10, dc1.example.net 6; by VLAN, 80 3, 1 2, 511 2, 2502 2" in text
    assert "Ask again for less, with mac (a MAC address or any part of one, in any spelling), vlan, interface" in text
    assert not narrowed.is_error and len(narrowed.structured_content["items"]) == 1


@pytest.mark.anyio
async def test_filters_take_one_value_for_a_list_and_ignore_blank_ones(nexus: Engine) -> None:
    async with Client(build_server(nexus)) as client:
        result = await client.call_tool("mac_table", {"mac": "", "vlan": 80, "interface": " "})
    assert not result.is_error
    assert [item["mac"] for item in result.structured_content["items"]] == ["0200.0000.0022", "0200.0000.0023", "0200.0000.0024"]


@pytest.mark.anyio
async def test_a_filter_that_cant_match_anything_says_how_to_write_one(nexus: Engine) -> None:
    async with Client(build_server(nexus)) as client:
        result = await client.call_tool("arp_table", {"address": "core1"})
    assert result.is_error and "isn't an IP address or network" in result.content[0].text


@pytest.mark.anyio
async def test_a_graph_too_big_for_one_answer_asks_for_a_focus_which_fits(nexus: Engine) -> None:
    async with Client(build_server(nexus, max_answer=2_000)) as client:
        refused = await client.call_tool("topology", {})
        host = await client.call_tool("topology", {"focus": "02-00-00-00-00-26"})
    assert refused.is_error
    assert "The graph at layer 2 holds 2 devices," in refused.content[0].text
    assert "Ask again with focus: the devices, hosts (by address or MAC), networks, or links" in refused.content[0].text
    assert not host.is_error
    nodes = {node["id"]: node for node in host.structured_content["nodes"]}
    assert set(nodes) == {"198.18.9.20", "core1.example.net"}
    # The switch at the far end comes without its evidence: focus on it for that.
    assert nodes["198.18.9.20"]["evidence"] and nodes["core1.example.net"]["evidence"] == []


@pytest.mark.anyio
async def test_show_output_is_cut_off_where_an_answer_would_be_too_big(inventory: Inventory) -> None:
    async with Client(build_server(Engine(inventory, platforms={"fake": FakePlatform}), max_answer=4)) as client:
        result = await client.call_tool("show", {"device": "leaf1", "command": "show version"})
    assert result.structured_content["truncated"] is True
    # About 3 characters a token.
    assert result.structured_content["output"].startswith("leaf1: ran s\n... [truncated at 12 characters]")


def test_an_answer_limit_asked_for_is_a_whole_number_of_tokens_and_zero_is_none() -> None:
    assert asked_limit(None, 20_000) == 20_000
    assert asked_limit({}, 20_000) == 20_000
    assert asked_limit({ANSWER_HEADER: " 8192 "}, 20_000) == 8192
    assert asked_limit({ANSWER_HEADER: "0"}, 20_000) is None
    for wrong in ("", "-5", "8k", "1e4", "\u0663"):
        with pytest.raises(ValueError, match=ANSWER_HEADER):
            asked_limit({ANSWER_HEADER: wrong}, 20_000)


async def changed_engine(inventory: Inventory) -> tuple[Engine, Poller]:
    """
    An engine whose poller polled the changing platform at 1000, before leaf1's OSPF neighbor went and its default
    route moved, and again at 1030, after. Its clock stays at 1030.
    """
    ChangingPlatform.changed = False
    poller = Poller(inventory, platforms={"fake": ChangingPlatform}, interval=30, clock=lambda: now[0])
    now = [1000.0]
    await poller.poll()
    ChangingPlatform.changed = True
    now[0] = 1030.0
    await poller.poll()
    return Engine(inventory, platforms={"fake": ChangingPlatform}, statistics=poller), poller


@pytest.mark.anyio
async def test_list_devices_opens_with_what_goes_on_and_says_so_only_where_the_server_polls_and_tells_it(
    inventory: Inventory, counter_reads: dict[str, int]
) -> None:
    engine, _ = await changed_engine(inventory)
    unkept = Poller(inventory, platforms={"fake": FakePlatform}, interval=30, history=False)
    told = {}
    for name, server in (
        ("history", build_server(engine)),
        ("counters", build_server(Engine(inventory, platforms={"fake": FakePlatform}, statistics=unkept))),
        ("plain", build_server(Engine(inventory, platforms={"fake": FakePlatform}))),
        ("untold", build_server(engine, events=False)),
    ):
        async with Client(server) as client:
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}
            listed = await client.call_tool("list_devices", {})
            told[name] = (tools["list_devices"].description or "", client.instructions or "", listed)
    description, instructions, listed = told["history"]
    assert list(listed.structured_content) == ["events", "items", "errors", "changes"]
    [lost] = [line for line in listed.structured_content["events"] if "OSPF" in line]
    assert lost.startswith("Going on, ") and "leaf1's OSPF neighbor 10.0.0.2" in lost
    # The model reads the events before the devices.
    assert listed.content[0].text.index(lost) < listed.content[0].text.index('"leaf1"')
    assert "list_devices opens with events" in instructions
    assert "a cable losing packets, an adjacency lost, a device unreachable or restarted." in " ".join(description.split())
    description, instructions, _ = told["counters"]
    assert "a cable losing packets." in " ".join(description.split()) and "an adjacency lost" not in description
    # A server that doesn't poll can't say what is going on, and an empty list would read as nothing: it answers as
    # list_devices did before there were events, and so does one told not to say (a game's arm without them).
    for name in ("plain", "untold"):
        description, instructions, listed = told[name]
        assert "opens with events" not in description and "opens with events" not in instructions
        assert list(listed.structured_content) == ["items", "errors", "changes"]
    assert told["untold"][2].structured_content["changes"] == told["history"][2].structured_content["changes"]


@pytest.mark.anyio
async def test_a_table_s_answer_says_what_changed_lately_in_the_rows_asked_for(
    inventory: Inventory, counter_reads: dict[str, int]
) -> None:
    engine, _ = await changed_engine(inventory)
    async with Client(build_server(engine)) as client:
        assert "keeps what changed in them" in (client.instructions or "")
        neighbors = (await client.call_tool("ospf_neighbors", {})).structured_content
        toward = (await client.call_tool("routes", {"destination": "203.0.113.5"})).structured_content
        hosts = (await client.call_tool("routes", {"destination": "198.51.100.8/30"})).structured_content
        lldp = (await client.call_tool("lldp_neighbors", {})).structured_content
    # The neighbor that went isn't among the items: only changes says it was there.
    assert neighbors["items"] == []
    assert neighbors["changes"] == [
        "less than a minute ago (between 00:16:40 and 00:17:10 UTC): leaf1's OSPF neighbor 10.0.0.2 on ethernet-1/49.0 "
        "is gone; it was full."
    ]
    # The default route carries traffic toward any address; the hosts' network's own route didn't change.
    assert toward["changes"] == [
        "less than a minute ago (between 00:16:40 and 00:17:10 UTC): leaf1's static route to 0.0.0.0/0 changed: "
        "next_hops from via 10.0.0.1 to via 10.0.0.5."
    ]
    assert (hosts["changes"], lldp["changes"]) == ([], [])


@pytest.mark.anyio
async def test_the_changes_tool_tells_the_model_what_changed_and_gives_a_client_the_records(
    inventory: Inventory, counter_reads: dict[str, int]
) -> None:
    engine, _ = await changed_engine(inventory)
    async with Client(build_server(engine)) as client:
        result = await client.call_tool("changes", {"minutes": 10})
        only = await client.call_tool("changes", {"devices": ["leaf2"], "tables": "routes"})
        refused = await client.call_tool("changes", {"tables": ["arp_table"]})
    assert result.content[0].text.splitlines() == [
        "NetGPT's history of these tables begins less than a minute ago (00:16:40 UTC): nothing before it is known.",
        "What changed in these tables over the last 10 minutes, oldest first:",
        "- less than a minute ago (between 00:16:40 and 00:17:10 UTC): leaf1's OSPF neighbor 10.0.0.2 on "
        "ethernet-1/49.0 is gone; it was full.",
        "- less than a minute ago (between 00:16:40 and 00:17:10 UTC): leaf1's static route to 0.0.0.0/0 changed: "
        "next_hops from via 10.0.0.1 to via 10.0.0.5.",
    ]
    found = result.structured_content
    assert [(change["device"], change["table"], change["kind"]) for change in found["changes"]] == [
        ("leaf1", "ospf_neighbors", "removed"),
        ("leaf1", "routes", "changed"),
    ]
    assert "Nothing changed in these tables over the last hour." in only.content[0].text
    assert refused.is_error and "not of arp_table" in refused.content[0].text


@pytest.mark.anyio
async def test_a_server_whose_poller_keeps_no_history_offers_no_changes_and_its_tables_say_none(
    inventory: Inventory, counter_reads: dict[str, int]
) -> None:
    poller = Poller(inventory, platforms={"fake": ChangingPlatform}, interval=30, history=False)
    async with Client(build_server(Engine(inventory, platforms={"fake": ChangingPlatform}, statistics=poller))) as client:
        offered = {tool.name for tool in (await client.list_tools()).tools}
        routes = (await client.call_tool("routes", {})).structured_content
        instructions = client.instructions or ""
    assert "changes" not in offered and "interface_traffic" in offered
    assert routes["changes"] == [] and "keeps what changed" not in instructions


@pytest.mark.anyio
async def test_a_table_asked_for_at_a_moment_is_as_netgpt_last_read_it_then(
    inventory: Inventory, counter_reads: dict[str, int]
) -> None:
    engine, _ = await changed_engine(inventory)
    async with Client(build_server(engine)) as client:
        assert "15 minutes ago or 23:38:20" in (client.instructions or "")
        then = (await client.call_tool("ospf_neighbors", {"at": "00:16:50"})).structured_content
        now = (await client.call_tool("ospf_neighbors", {})).structured_content
        toward = (await client.call_tool(
            "routes", {"devices": ["leaf1"], "destination": "203.0.113.5", "at": "30 seconds ago"}
        )).structured_content
        early = (await client.call_tool("ospf_neighbors", {"at": "5 minutes ago"})).structured_content
        arp = await client.call_tool("arp_table", {"at": "00:16:50"})
    # The neighbor that went is there as it was then, though it isn't now; nothing had changed in the minutes before.
    assert [(item["device"], item["router_id"], item["state"]) for item in then["items"]] == [("leaf1", "10.0.0.2", "full")]
    assert (then["changes"], now["items"]) == ([], [])
    assert [hop["address"] for hop in toward["items"][0]["next_hops"]] == ["10.0.0.1"]
    # Before the history begins, nothing is known of any device, and a device that couldn't be read has none.
    assert early["items"] == [] and {error["device"]: error["error"] for error in early["errors"]} == {
        name: f"NetGPT kept nothing of {name}'s tables by 00:12:10 UTC." for name in ("leaf1", "leaf2", "broken", "mystery")
    }
    then_errors = {error["device"] for error in then["errors"]}
    assert then_errors == {"broken", "mystery"}
    # ARP and MAC tables aren't kept, so their tools don't offer at, and refuse it rather than answer for now.
    assert arp.is_error and "NetGPT keeps no history of ARP and MAC tables" in arp.content[0].text


@pytest.mark.anyio
async def test_a_path_and_a_view_at_a_moment_come_from_the_tables_as_they_were(
    inventory: Inventory, counter_reads: dict[str, int]
) -> None:
    engine, _ = await changed_engine(inventory)
    async with Client(build_server(engine, display=True)) as client:
        ends = {"source": "leaf1", "destination": "203.0.113.5"}
        then = (await client.call_tool("forwarding_path", ends | {"at": "00:16:40"})).structured_content
        now = (await client.call_tool("forwarding_path", ends)).structured_content
        drawn = await client.call_tool("display", {"title": "Before", "at": "00:16:40"})
        unreadable = await client.call_tool("topology", {"at": 15})
        too_old = await client.call_tool("topology", {"at": "2 days ago"})
    # Before leaf1's default route moved, it went to spine1; now its next hop is on no network leaf1 is on.
    assert (then["outcome"], [hop["node"] for hop in then["hops"]]) == ("left_inventory", ["leaf1", "spine1"])
    assert now["outcome"] == "unresolved"
    # The page draws the view as it was, and says so; the model is told too, and that it has no hosts.
    assert drawn.structured_content["at"] == 1000
    assert "as it was at 1970-01-01 00:16:40 UTC" in drawn.content[0].text and "no hosts" in drawn.content[0].text
    assert not any(node["kind"] == "host" for node in drawn.structured_content["nodes"])
    assert unreadable.is_error and "'15' isn't a moment NetGPT can read. Say how long ago" in unreadable.content[0].text
    assert too_old.is_error and "keeps the tables' history for 1 hour, and 2 days ago is further back" in too_old.content[0].text


@pytest.mark.anyio
async def test_at_is_offered_only_where_netgpt_keeps_the_tables_history(
    inventory: Inventory, counter_reads: dict[str, int]
) -> None:
    def offering(statistics: Poller | None) -> Engine:
        return Engine(inventory, platforms={"fake": ChangingPlatform}, statistics=statistics)

    offers: list[set[str]] = []
    for engine in (
        offering(Poller(inventory, platforms={"fake": ChangingPlatform}, interval=30)),
        offering(Poller(inventory, platforms={"fake": ChangingPlatform}, interval=30, history=False)),
        offering(None),
    ):
        async with Client(build_server(engine, display=True)) as client:
            tools = (await client.list_tools()).tools
            offers.append({tool.name for tool in tools if "at" in tool.input_schema.get("properties", {})})
            # Without history, the tools answer for now as they did.
            assert not (await client.call_tool("routes", {})).is_error
    assert offers == [
        {"lldp_neighbors", "interfaces", "routes", "bgp_sessions", "ospf_neighbors", "ospf_interfaces", "topology",
         "forwarding_path", "display"},
        set(),
        set(),
    ]
