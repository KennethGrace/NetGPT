"""
Tests for the SR Linux driver. They replay JSON-RPC responses recorded from leaf1
in the containerlab lab (SR Linux 25.10.5) through httpx's mock transport, so the
parsers are checked against real device output rather than against assumptions.
"""

from __future__ import annotations

from datetime import UTC, datetime

import httpx
import pytest

from netgpt.inventory import Credentials, Device
from netgpt.platforms import PlatformError
from netgpt.platforms.srlinux import SRLinuxPlatform
from netgpt.primitives import NextHop

from fakes import replay


@pytest.fixture(autouse=True)
def lab_password(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NETGPT_TEST_PASSWORD", "not-used-by-the-mock")


def leaf1(fixtures: dict[str, str], name: str = "leaf1") -> tuple[SRLinuxPlatform, list[str]]:
    transport, requests = replay(fixtures)
    device = Device(name=name, host="172.20.20.21", platform="nokia_srlinux", credentials="lab")
    credentials = Credentials(username="admin", password_env="NETGPT_TEST_PASSWORD")
    return SRLinuxPlatform(device, credentials, transport=transport), requests


@pytest.mark.anyio
async def test_lldp_neighbors() -> None:
    platform, _ = leaf1({"/system/lldp": "lldp.json"})
    async with platform:
        neighbors = await platform.lldp_neighbors()
    fabric = [(n.interface, n.neighbor, n.neighbor_interface) for n in neighbors if n.interface != "mgmt0"]
    assert fabric == [("ethernet-1/49", "spine1", "ethernet-1/1")]


@pytest.mark.anyio
async def test_arp_table_shows_fabric_and_attached_host() -> None:
    platform, _ = leaf1({"/interface": "arp.json"})
    async with platform:
        entries = {(e.interface, e.ip_address, e.mac) for e in await platform.arp_table()}
    assert ("ethernet-1/49.0", "192.168.0.0", "1A:11:04:FF:00:01") in entries
    assert ("ethernet-1/1.0", "192.168.11.2", "AA:C1:AB:53:FD:C8") in entries


BGP = "/network-instance[name=*]/protocols/bgp/neighbor"


@pytest.mark.anyio
async def test_bgp_sessions_say_each_peer_and_its_router_id_in_every_network_instance() -> None:
    platform, requests = leaf1({BGP: "enterprise/dc-border1/bgp.json"}, "dc-border1")
    async with platform:
        sessions = {(session.network_instance, session.peer_address): session for session in await platform.bgp_sessions()}
    # One get for every network instance's neighbors.
    assert requests == ["/network-instance[name=*]/protocols/bgp/neighbor[peer-address=*]"]
    underlay = sessions["default", "10.254.1.4"]
    assert (underlay.peer_as, underlay.peer_router_id, underlay.description, underlay.group) == (65100, "10.255.1.1", "dc-spine1", "underlay")
    assert (underlay.local_address, underlay.local_as, underlay.state, underlay.families) == ("10.254.1.5", 65103, "Established", ["ipv4-unicast"])
    assert (underlay.flaps, underlay.received_prefixes, underlay.active_prefixes, underlay.last_error) == (0, 4, 4, None)
    # What dc-border1 announces to the spine: its two loopbacks.
    assert underlay.sent_prefixes == 2
    # The EVPN overlay to the same spine's loopback, which sent the same router ID.
    overlay = sessions["default", "10.255.1.1"]
    assert (overlay.peer_router_id, overlay.peer_as, overlay.families, overlay.received_prefixes) == ("10.255.1.1", 65500, ["evpn"], 25)
    # The IP-VRF's sessions to the HQ cores.
    assert {(session.peer_address, session.description) for (instance, _), session in sessions.items() if instance == "prod"} == {
        ("10.254.2.0", "hq-core1"), ("10.254.2.2", "hq-core2")
    }


@pytest.mark.anyio
async def test_a_session_that_went_down_says_which_side_sent_the_notification_that_ended_it_and_when() -> None:
    # br1 with carrier-b's peer AS set wrong: carrier-b opened as 64501, and br1 refused it.
    platform, _ = leaf1({BGP: "enterprise/br1/bgp-carrier-b-down.json"}, "br1")
    async with platform:
        sessions = {session.description: session for session in await platform.bgp_sessions()}
    down = sessions["carrier-b"]
    assert (down.state, down.peer_as, down.flaps, down.received_prefixes) == ("Active", 64599, 1, 0)
    assert down.last_error == "Open Message Error (Bad Peer As), sent to the peer"
    assert down.last_error_at == datetime(2026, 12, 14, 19, 35, 9, tzinfo=UTC)
    # br1 still announces its two networks to carrier-a, and nothing to carrier-b.
    assert (sessions["carrier-a"].sent_prefixes, down.sent_prefixes) == (2, 0)
    # The router ID it sent when the session last opened.
    assert down.peer_router_id == "100.64.2.0"
    assert (sessions["carrier-a"].state, sessions["carrier-a"].last_error) == ("Established", None)


@pytest.mark.anyio
async def test_a_device_without_bgp_has_no_sessions() -> None:
    platform, _ = leaf1({BGP: "enterprise/hq-acc1/bgp.json"}, "hq-acc1")
    async with platform:
        assert await platform.bgp_sessions() == []


@pytest.mark.anyio
async def test_a_port_in_a_lag_names_it_and_a_device_without_lags_has_none() -> None:
    platform, _ = leaf1({"/interface[name=*]/subinterface": "enterprise/hq-acc1/interfaces.json"}, "hq-acc1")
    async with platform:
        interfaces = {interface.name: interface for interface in await platform.interfaces()}
    members = {name: (item.aggregate, item.mode, item.network_instance) for name, item in interfaces.items() if item.aggregate}
    assert members == {"ethernet-1/49": ("lag1", "bridged", None), "ethernet-1/50": ("lag1", "bridged", None)}
    assert (interfaces["lag1.110"].network_instance, interfaces["lag1.120"].network_instance) == ("vlan110", "vlan120")
    platform, _ = leaf1({"/interface[name=*]/subinterface": "lab/leaf1/interfaces.json"})
    async with platform:
        assert not [item for item in await platform.interfaces() if item.aggregate]


@pytest.mark.anyio
async def test_mac_table_without_bridging_is_empty() -> None:
    platform, _ = leaf1({"/network-instance": "mac_table_empty.json"})
    async with platform:
        assert await platform.mac_table() == []


@pytest.mark.anyio
async def test_a_switch_bridges_its_ports_and_learns_where_each_mac_is() -> None:
    # Recorded from switch1, which bridges ethernet-1/1 to 1/3 in the mac-vrf 'lan'.
    platform, _ = leaf1({"/interface": "lab/switch1/interfaces.json", "/network-instance": "lab/switch1/mac_table.json"}, "switch1")
    async with platform:
        interfaces = await platform.interfaces()
        macs = await platform.mac_table()
    assert [(i.name, i.network_instance, i.mode, i.addresses) for i in interfaces] == [
        ("ethernet-1/1.0", "lan", "bridged", []),
        ("ethernet-1/2.0", "lan", "bridged", []),
        ("ethernet-1/3.0", "lan", "bridged", []),
        ("mgmt0.0", "mgmt", "routed", ["172.20.20.41/24"]),
    ]
    assert ("lan", "AA:C1:AB:FE:3F:C0", "ethernet-1/3.0", "learnt") in {
        (m.network_instance, m.mac, m.interface, m.entry_type) for m in macs
    }


@pytest.mark.anyio
async def test_a_router_routes_its_ports() -> None:
    platform, requests = leaf1({"/interface": "lab/leaf1/interfaces.json"})
    async with platform:
        interfaces = {i.name: i for i in await platform.interfaces()}
    assert (interfaces["ethernet-1/49.0"].mode, interfaces["ethernet-1/49.0"].addresses) == ("routed", ["192.168.0.1/31"])
    assert (interfaces["ethernet-1/1.0"].network_instance, interfaces["ethernet-1/1.0"].oper_state) == ("default", "up")
    assert len(requests) == 1  # one call, five narrow paths


@pytest.mark.anyio
async def test_each_configured_port_reports_its_counters_and_speed() -> None:
    platform, requests = leaf1({"/interface[name=*]/oper-state": "lab/leaf1/interface_counters.json"})
    async with platform:
        counters = {found.interface: found for found in await platform.interface_counters()}
    # leaf1 lists 59 ports, but only the configured ones have counters.
    assert {port: found.speed_bps for port, found in counters.items()} == {
        "ethernet-1/1": 25 * 10**9,
        "ethernet-1/49": 100 * 10**9,
        "mgmt0": 10**9,
    }
    port = counters["ethernet-1/1"]
    assert (port.oper_state, port.in_octets, port.out_octets, port.in_errors, port.in_discards) == ("up", 38886, 535210, 17, 23)
    assert (port.carrier_transitions, counters["mgmt0"].carrier_transitions) == (0, 1)
    assert len(requests) == 1  # one call, three narrow paths


@pytest.mark.anyio
async def test_a_poll_reads_the_ports_and_their_output_queues_in_one_call() -> None:
    # Recorded from the WAN lab's hq-core, whose ethernet-1/1 had dropped 223 packets from its best-effort queue.
    platform, requests = leaf1({"/interface[name=*]/oper-state": "wan/hq-core/counters.json"}, name="hq-core")
    async with platform:
        ports, queues = await platform.counters()
    assert len(requests) == 1  # one call, five narrow paths
    out_errors = {port.interface: port.out_errors for port in ports}
    assert out_errors["ethernet-1/1"] == 223
    # Every port with QoS state has 16 output queues, each carrying one forwarding class; management has none.
    by_port: dict[str, dict[str, object]] = {}
    for queue in queues:
        by_port.setdefault(queue.interface, {})[queue.queue] = queue
    assert sorted(by_port) == ["ethernet-1/1", "ethernet-1/10", "ethernet-1/20", "ethernet-1/3"]
    assert {len(each) for each in by_port.values()} == {16}
    best_effort = by_port["ethernet-1/1"]["unicast-0"]
    assert best_effort.forwarding_classes == ["fc0"]  # type: ignore[attr-defined]
    assert (best_effort.dropped_packets, best_effort.dropped_octets) == (223, 337622)  # type: ignore[attr-defined]
    # SR Linux counts each queue's drops as its port's output errors too.
    for port in ports:
        dropped = sum(queue.dropped_packets for queue in queues if queue.interface == port.interface)
        assert port.out_errors == dropped
    assert SRLinuxPlatform.queue_drops_counted_in == "out_errors"


@pytest.mark.anyio
async def test_a_router_says_what_it_is_and_when_it_started_in_one_call() -> None:
    # Recorded from the WAN lab's hq-core.
    platform, requests = leaf1({"/system/name": "wan/hq-core/system.json"}, name="hq-core")
    async with platform:
        [system] = await platform.system()
    assert len(requests) == 1  # its name, its software, and its chassis
    assert (system.device, system.hostname, system.model, system.os, system.version, system.serial) == (
        "hq-core", "hq-core", "7220 IXR-D2L", "SR Linux", "v25.10.5-111-g6fbddec84ef", "Sim Serial No."
    )
    assert system.booted == datetime(2026, 12, 12, 6, 21, 19, tzinfo=UTC)
    # Up from 06:21:19 to 00:01:43 the next day, by the router's own clock.
    assert system.uptime_seconds == 17 * 3600 + 40 * 60 + 24


@pytest.mark.anyio
async def test_routes_resolve_next_hops() -> None:
    platform, _ = leaf1({"/network-instance": "route_table.json"})
    async with platform:
        routes = {route.prefix: route for route in await platform.routes("default")}
    # A static route's next hop is indirect: an address, resolved through another route.
    assert routes["192.168.0.0/16"].protocol == "static"
    assert routes["192.168.0.0/16"].next_hops == [NextHop(address="192.168.0.0")]
    # Connected routes point at the interface, not at the router's own address.
    assert routes["192.168.11.0/24"].protocol == "local"
    assert routes["192.168.11.0/24"].next_hops == [NextHop(interface="ethernet-1/1.0")]
    assert routes["192.168.0.0/31"].next_hops == [NextHop(interface="ethernet-1/49.0")]
    # The device's own addresses, and the subnet broadcast, are received rather than forwarded.
    assert routes["192.168.11.1/32"].next_hops == [NextHop(action="receive")]
    assert routes["192.168.11.255/32"].next_hops == [NextHop(action="receive")]
    assert routes["192.168.0.0/16"].active is True and routes["192.168.0.0/16"].preference == 5


@pytest.mark.anyio
async def test_show_returns_cli_text() -> None:
    platform, _ = leaf1({"show version": "show_version.json"})
    async with platform:
        result = await platform.show("show version")
    assert "Software Version     : v25.10.5" in result.output


@pytest.mark.anyio
async def test_a_command_srlinux_does_not_know_comes_back_with_ones_it_does() -> None:
    platform, _ = leaf1({"show interfaces": "show_unknown_command.json"})
    async with platform:
        with pytest.raises(PlatformError, match="Unknown token 'interfaces'") as raised:
            await platform.show("show interfaces")
    assert "show interface brief" in str(raised.value) and "mac_table" in str(raised.value)
    # OSPF's commands are the ones models guess at most, often in SR OS's spelling (show router ospf).
    assert "info from running network-instance default protocols ospf" in str(raised.value)
    assert "ospf_neighbors" in str(raised.value)


@pytest.mark.anyio
async def test_a_ping_srlinux_refuses_comes_back_without_the_show_examples() -> None:
    # Recorded from switch1, whose 'lan' is a mac-vrf: it bridges, and has no addresses to ping from.
    platform, _ = leaf1({"ping": "ping_unknown_instance.json"}, "switch1")
    async with platform:
        with pytest.raises(PlatformError, match="Must be an existing network namespace") as raised:
            await platform.ping("192.168.12.2", 3, "lan")
    assert "show interface brief" not in str(raised.value)


@pytest.mark.anyio
async def test_ping_across_the_fabric() -> None:
    platform, requests = leaf1({"ping": "ping_ok.json"})
    async with platform:
        result = await platform.ping("192.168.12.2", 3, "default")
    assert (result.source, result.sent, result.received) == ("leaf1", 3, 3)
    assert result.rtt_avg_ms is not None
    assert requests == ["ping 192.168.12.2 network-instance default -c 3 -W 1"]


@pytest.mark.anyio
@pytest.mark.parametrize("fixture", ["ping_unreachable.json", "ping_unreachable_error.json"])
async def test_unanswered_ping_is_a_result_whichever_way_srlinux_reports_it(fixture: str) -> None:
    platform, _ = leaf1({"ping": fixture})
    async with platform:
        result = await platform.ping("192.168.99.9", 2, "default")
    assert (result.sent, result.received, result.rtt_avg_ms) == (2, 0, None)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "destination, count, network_instance",
    [
        ("192.168.12.2; tools system reboot", 3, "default"),
        ("spine1", 3, "default"),
        ("192.168.12.2", 3, "default -c 100000"),
        ("192.168.12.2", 50, "default"),
    ],
)
async def test_ping_validates_before_sending(destination: str, count: int, network_instance: str) -> None:
    platform, requests = leaf1({})
    async with platform:
        with pytest.raises(PlatformError):
            await platform.ping(destination, count, network_instance)
    assert requests == []


@pytest.mark.anyio
async def test_a_device_that_doesn_t_answer_says_how_long_netgpt_waited() -> None:
    def no_answer(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("", request=request)  # httpx's timeouts often have no message.

    device = Device(name="leaf1", host="172.20.20.21", platform="nokia_srlinux", credentials="lab")
    credentials = Credentials(username="admin", password_env="NETGPT_TEST_PASSWORD")
    async with SRLinuxPlatform(device, credentials, transport=httpx.MockTransport(no_answer)) as platform:
        with pytest.raises(PlatformError, match="^leaf1: no JSON-RPC answer from 172.20.20.21 within 30 seconds.$"):
            await platform.lldp_neighbors()
