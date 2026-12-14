"""
Tests for the engine on its own, with no face in front of it: it reads the network,
and refuses what it won't do with errors of its own, for each face to translate (the
MCP server into a tool error, the HTTP API into a refusal).
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import pytest

from netgpt import engine as engine_module
from netgpt.engine import Engine, RequestError, SharedReads
from netgpt.guard import GuardError
from netgpt.inventory import Inventory, InventoryError
from netgpt.platforms import PlatformError
from netgpt.primitives import BgpSession, Interface, NextHop, Route, SystemInfo
from netgpt.statistics import Poller

from fakes import CabledPlatform, FakePlatform


@pytest.fixture
def engine(inventory: Inventory) -> Engine:
    return Engine(inventory, platforms={"fake": FakePlatform})


@pytest.mark.anyio
async def test_the_engine_reads_the_network_without_any_face(engine: Engine) -> None:
    topology = await engine.topology()
    assert [(node.id, node.kind) for node in topology.nodes] == [
        ("leaf1", "device"), ("leaf2", "device"), ("broken", "device"), ("mystery", "device"),
        ("spine1", "neighbor"), ("198.51.100.11", "host"), ("198.51.100.12", "host"),
    ]
    path = await engine.forwarding_path("198.51.100.11", "203.0.113.5")
    assert (path.outcome, path.nodes) == ("left_inventory", ["198.51.100.11", "leaf1", "spine1"])
    view = await engine.view("leaf1's host", focus=["198.51.100.11"])
    assert view.emphasis["198.51.100.11"] == "focus" and view.emphasis["leaf1"] == "near"
    assert [device.name for device in engine.devices()] == ["leaf1", "leaf2", "broken", "mystery"]


class PeeringPlatform(FakePlatform):
    """The fake platform, with leaf1 peering with spine1 over BGP, and leaf2's sessions unreadable."""

    async def bgp_sessions(self) -> list[BgpSession]:
        if self.device.name != "leaf1":
            raise PlatformError(f"{self.device.name}: BGP timed out")
        return [BgpSession(
            device="leaf1", network_instance="default", peer_address="10.255.0.1", peer_as=64512, peer_router_id="10.255.0.1",
            local_as=65000, description="spine1", state="Established",
        )]


@pytest.mark.anyio
async def test_the_layer_2_graph_learns_a_neighbors_router_id_from_bgp_and_no_errors_from_it(inventory: Inventory) -> None:
    plain = await Engine(inventory, platforms={"fake": FakePlatform}).topology()
    peered = await Engine(inventory, platforms={"fake": PeeringPlatform}).topology()
    spine1 = next(node for node in peered.nodes if node.id == "spine1")
    assert (spine1.router_id, spine1.asn) == ("10.255.0.1", 64512)
    assert [node.id for node in peered.nodes] == [node.id for node in plain.nodes]
    assert peered.errors == plain.errors  # leaf2's BGP failing leaves its peers' addresses apart, and nothing more


@pytest.mark.anyio
async def test_the_devices_say_what_they_are_from_the_history_where_it_has_them(
    inventory: Inventory, counter_reads: dict[str, int], table_reads: list[tuple[str, str]]
) -> None:
    now = [FakePlatform.booted.timestamp() + 7200]
    poller = Poller(inventory, platforms={"fake": FakePlatform}, interval=30, clock=lambda: now[0])
    await poller.poll()
    now[0] += 30
    table_reads.clear()
    listed = await Engine(inventory, platforms={"fake": FakePlatform}, statistics=poller).described()
    # broken couldn't be polled, so it alone is asked now (and fails); mystery's platform isn't one this engine has.
    assert table_reads == [("broken", "system")]
    systems = {device.name: device.system for device in listed.items}
    assert list(systems) == ["leaf1", "leaf2", "broken", "mystery"]
    leaf1 = systems["leaf1"]
    assert leaf1 is not None and (leaf1.model, leaf1.os, leaf1.version) == ("7220 IXR-D2L", "SR Linux", "v25.10.5")
    # The history keeps when it started, not how long it had been up, which is worked out for the moment of the answer.
    assert leaf1.uptime_seconds == 7230
    assert (systems["broken"], systems["mystery"]) == (None, None)
    assert [(error.device, error.error) for error in listed.errors][0] == ("broken", "broken: connection refused")
    assert [error.device for error in listed.errors] == ["broken", "mystery"]


@pytest.mark.anyio
async def test_the_devices_say_what_they_are_now_without_history(engine: Engine, table_reads: list[tuple[str, str]]) -> None:
    listed = await engine.described()
    assert table_reads == [("leaf1", "system"), ("leaf2", "system"), ("broken", "system")]
    leaf1 = listed.items[0].system
    assert leaf1 is not None and (leaf1.booted, leaf1.uptime_seconds) == (FakePlatform.booted, 3600)
    assert listed.changes == []


class SilentPlatform(FakePlatform):
    """The fake platform, where leaf2 never says what it is."""

    async def system(self) -> list[SystemInfo]:
        if self.device.name == "leaf2":
            await asyncio.sleep(10)
        return await super().system()


@pytest.mark.anyio
async def test_a_device_that_doesn_t_say_what_it_is_holds_the_list_up_only_so_long(
    inventory: Inventory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(engine_module, "SYSTEM_DEADLINE", 0.05)
    listed = await Engine(inventory, platforms={"fake": SilentPlatform}).described()
    assert [device.name for device in listed.items] == ["leaf1", "leaf2", "broken", "mystery"]
    assert listed.items[0].system is not None and listed.items[1].system is None
    assert ("leaf2", "leaf2 didn't answer within 0.05 seconds.") in [(error.device, error.error) for error in listed.errors]


@pytest.mark.anyio
async def test_a_device_that_restarted_says_so_beside_the_list(
    inventory: Inventory, counter_reads: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [FakePlatform.booted.timestamp() + 7200]
    poller = Poller(inventory, platforms={"fake": FakePlatform}, interval=30, clock=lambda: now[0])
    await poller.poll()
    now[0] += 30
    restarted = datetime(2026, 12, 1, 2, 0, 20, tzinfo=UTC)
    monkeypatch.setattr(FakePlatform, "booted", restarted)
    await poller.poll()
    engine = Engine(inventory, platforms={"fake": FakePlatform}, statistics=poller)
    listed = await engine.described()
    assert any(
        "leaf1's system changed: booted from 2026-12-01T00:00:00Z to 2026-12-01T02:00:20Z" in line for line in listed.changes
    )
    # Up 10 seconds now; as it was 30 seconds ago, up since the first of the month.
    assert listed.items[0].system is not None and listed.items[0].system.uptime_seconds == 10
    [then] = (await engine.at("30 seconds ago").system(["leaf1"])).items
    assert (then.booted, then.uptime_seconds) == (datetime(2026, 12, 1, tzinfo=UTC), 7200)


@pytest.mark.anyio
async def test_the_engine_refuses_with_errors_of_its_own_before_asking_a_device(engine: Engine, commands_run: list[str]) -> None:
    with pytest.raises(InventoryError, match="outside the inventory's sweep networks"):
        await engine.ping_sweep("10.20.48.0/24")
    with pytest.raises(RequestError, match="the limit is 1024"):
        await engine.ping_sweep("198.18.0.0/21")
    with pytest.raises(RequestError):
        await engine.ping_sweep("not a network")
    with pytest.raises(GuardError):
        await engine.show("leaf1", "info > /tmp/exfil")
    with pytest.raises(RequestError, match="isn't polling"):
        await engine.traffic()
    assert commands_run == []


@pytest.mark.anyio
async def test_an_engine_polls_only_while_a_face_holds_it_running(inventory: Inventory, counter_reads: dict[str, int]) -> None:
    async with Engine(inventory, platforms={"fake": FakePlatform}).running():
        pass  # An engine with no poller runs without one.
    poller = Poller(inventory, platforms={"fake": FakePlatform}, interval=0.01)
    engine = Engine(inventory, platforms={"fake": FakePlatform}, statistics=poller)
    async with engine.running():
        await asyncio.sleep(0.05)
    reads = counter_reads["leaf1"]
    assert reads >= 2
    await asyncio.sleep(0.05)
    assert counter_reads["leaf1"] == reads


@pytest.mark.anyio
async def test_traffic_finds_each_cable_from_lldp_and_says_what_was_lost_on_it(
    inventory: Inventory, counter_reads: dict[str, int]
) -> None:
    now = [1000.0]
    poller = Poller(inventory, platforms={"fake": CabledPlatform}, interval=30, clock=lambda: now[0])
    engine = Engine(inventory, platforms={"fake": CabledPlatform}, statistics=poller)
    await poller.poll()
    now[0] += 30
    await poller.poll()
    found = await engine.traffic(["leaf2"])
    [port] = found.items
    assert port.cable == "leaf1:ethernet-1/1"
    assert port.lost_in is not None and (port.lost_in.sender, port.lost_in.lost) == ("leaf1:ethernet-1/1", 100)


class BundledPlatform(CabledPlatform):
    """The cabled platform, with leaf2's end of the cable a member of an aggregate, named as Junos names it (a unit)."""

    async def interfaces(self) -> list[Interface]:
        if self.device.name == "broken":
            raise PlatformError("broken: connection refused")
        aggregate = "ae1" if self.device.name == "leaf2" else None
        return [Interface(device=self.device.name, name="ethernet-1/1.0", mode="bridged", aggregate=aggregate)]


@pytest.mark.anyio
async def test_a_cable_to_a_member_of_an_aggregate_allows_for_the_lacp_its_far_end_may_not_count(
    inventory: Inventory, counter_reads: dict[str, int]
) -> None:
    margins = []
    for platform in (CabledPlatform, BundledPlatform):
        FakePlatform.counter_reads.clear()
        now = [1000.0]
        poller = Poller(inventory, platforms={"fake": platform}, interval=30, clock=lambda: now[0])
        engine = Engine(inventory, platforms={"fake": platform}, statistics=poller)
        await poller.poll()
        now[0] += 30
        await poller.poll()
        [port] = (await engine.traffic(["leaf2"])).items
        assert port.lost_in is not None and port.lost_in.lost == 100
        margins.append(port.lost_in.margin_percent)
    # 30 seconds measured, a packet of LACP a second, of the 10,000 leaf1 sent.
    assert margins[1] == pytest.approx(margins[0] + 0.3, abs=0.01)


@pytest.mark.anyio
async def test_shared_reads_read_again_after_something_no_one_anticipated() -> None:
    shared = SharedReads(30, clock=lambda: 1000.0)
    tries = []

    async def fails() -> list[str]:
        tries.append(1)
        raise RuntimeError("a bug")

    for _ in range(2):
        with pytest.raises(RuntimeError):
            await shared.read(("leaf1", "lldp_neighbors", ()), fails)
    # A device's own failure is an answer, and kept; a bug isn't, and the next request tries again.
    assert len(tries) == 2


@pytest.mark.anyio
async def test_a_table_at_a_moment_nothing_read_or_one_its_device_failed_is_not_known(inventory: Inventory) -> None:
    now = [1000.0]
    poller = Poller(inventory, platforms={"fake": FakePlatform}, interval=30, clock=lambda: now[0])
    engine = Engine(inventory, platforms={"fake": FakePlatform}, statistics=poller)
    routes = [
        Route(device="leaf1", network_instance="default", prefix=prefix, protocol=protocol, next_hops=[hop])
        for prefix, protocol, hop in (
            ("10.0.0.0/31", "local", NextHop(interface="ethernet-1/49.0")), ("0.0.0.0/0", "static", NextHop(address="10.0.0.1"))
        )
    ]
    await poller.store.keep_tables(1000, "leaf1", {"routes": routes, "ospf_neighbors": []}, longest=poller.longest)
    # Five minutes go unread, then leaf1 answers again, and then fails.
    await poller.store.keep_tables(1300, "leaf1", {"routes": routes, "ospf_neighbors": []}, longest=poller.longest)
    await poller.store.keep_tables(1330, "leaf1", {"routes": "leaf1: connection refused"}, longest=poller.longest)
    now[0] = 1340.0

    def told(answer: object) -> dict[str, str]:
        return {error.device: error.error for error in getattr(answer, "errors")}

    unread = await engine.at("00:19:00").routes(["leaf1"])
    assert unread.items == [] and told(unread) == {
        "leaf1": "NetGPT last read leaf1's routes at 00:16:40 UTC, 2 minutes before 00:19:00 UTC, so how it was then "
        "isn't known."
    }
    read = await engine.at("00:16:50").routes(["leaf1"])
    assert {route.prefix for route in read.items} == {"10.0.0.0/31", "0.0.0.0/0"} and read.errors == []
    failed = await engine.at("00:22:15").routes(["leaf1"])
    assert told(failed) == {"leaf1": "NetGPT couldn't read leaf1 at 00:22:15 UTC: leaf1: connection refused"}
    # A table the device's platform never answered has no history, as it has no answer now.
    assert told(await engine.at("00:16:50").bgp_sessions(["leaf1"])) == {
        "leaf1": "leaf1's platform doesn't read bgp_sessions, so NetGPT has no history of it."
    }
    with pytest.raises(RequestError, match="NetGPT keeps no history of ARP and MAC tables"):
        await engine.at("00:16:50").arp_table()
    # Now is the engine itself.
    assert engine.at(None) is engine and engine.at(" now ") is engine
