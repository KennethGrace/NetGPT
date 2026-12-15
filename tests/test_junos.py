"""
Tests for the Junos driver: each query against NETCONF replies recorded from real
Junos 23.4 switches (a QFX5120 core and two EX4400 office switches, renamed by
lab/record_junos.py), and the CLI filtering that Junos's <command> RPC leaves to
the driver. The switches were recorded while their EVPN overlay was down, every
BGP session short of Established; core-bgp-established.xml is the core's sessions
after it came up. hq-core1 (vJunos-switch, an EX9214) and wan1 (vJunosEvolved, a
PTX10001) are the enterprise lab's, recorded the same way, and so are hq-core2's and
wan2's OSPF replies, recorded with MD5 on wan2's end of their link (and a keychain, a
stub area, and an NSSA on two spare ports of wan2's).
"""

from __future__ import annotations

import asyncio
import json
import re
from datetime import UTC, datetime
from pathlib import Path

import pytest

from netgpt.guard import JUNIPER_JUNOS, GuardError
from netgpt.inventory import Credentials, Device, Inventory, InventoryError
from netgpt.platforms.base import PlatformError
from netgpt.platforms.junos import CLI_HINT, JunosPlatform, NetconfOverSsh
from netgpt.primitives import DeviceInfo
from netgpt.topology import build_ospf

from fakes import JUNOS_FIXTURES, NetconfReplay

pytestmark = pytest.mark.anyio


class Scripted:
    """A NETCONF session that answers every RPC with the same reply."""

    def __init__(self, reply: str) -> None:
        self.reply = reply

    async def open(self) -> None:
        pass

    async def rpc(self, body: str) -> str:
        return self.reply

    async def close(self) -> None:
        pass


def junos(device: str, session: NetconfReplay | Scripted | None = None) -> tuple[JunosPlatform, NetconfReplay | Scripted]:
    session = session or NetconfReplay(device)
    info = Device(name=device, host="192.0.2.1", platform="juniper_junos", credentials="lab")
    return JunosPlatform(info, Credentials(username="netgpt", password_env="UNUSED"), session=session), session


async def test_a_switch_says_what_it_is_and_when_it_started() -> None:
    # Recorded from vJunos-switch, which is an EX9214 to Junos.
    platform, session = junos("vjunos")
    [system] = await platform.system()
    assert session.asked == ["<get-software-information/>", "<get-system-uptime-information/>", "<get-chassis-inventory/>"]
    assert (system.hostname, system.model, system.os, system.version, system.serial) == (
        "vjunos", "EX9214", "Junos", "23.2R1.14", "SERIAL"
    )
    # From the seconds Junos gives beside each time, on its own clock.
    assert (system.booted, system.uptime_seconds) == (datetime(2026, 12, 12, 5, 24, 25, tzinfo=UTC), 67080)


async def test_junos_evolved_is_told_from_junos() -> None:
    # Recorded from vJunosEvolved, a PTX router: its software lists the Yocto Linux beneath it.
    [system] = await junos("vevo")[0].system()
    assert (system.model, system.os, system.version) == (
        "JNP10001-36MR [PTX10001-36MR]", "Junos Evolved", "26.2R1.7-EVOI20260619095247-evo-builder-1"
    )
    assert system.booted == datetime(2026, 12, 12, 6, 46, 16, tzinfo=UTC)


async def test_lldp_names_each_neighbor_s_port_from_that_port_s_detail() -> None:
    platform, session = junos("core")
    neighbors = {neighbor.interface: neighbor for neighbor in await platform.lldp_neighbors()}
    assert set(neighbors) == {"em0", "xe-0/0/46", "xe-0/0/0", "xe-0/0/1"}
    south = neighbors["xe-0/0/0"]
    assert (south.neighbor, south.neighbor_interface, south.neighbor_chassis_id) == ("south", "xe-0/2/0", "d0:81:c5:26:f4:80")
    assert (neighbors["xe-0/0/46"].neighbor, neighbors["xe-0/0/46"].neighbor_interface) == ("lab-router", "xe-0/0/16")
    # The summary, then one detail per port.
    assert len(session.asked) == 1 + len(neighbors)


async def test_a_neighbor_that_sends_its_mac_as_its_port_is_known_by_the_port_s_description() -> None:
    platform, _ = junos("south")
    neighbors = {neighbor.interface: neighbor for neighbor in await platform.lldp_neighbors()}
    access_point = neighbors["ge-0/0/22"]
    assert (access_point.neighbor, access_point.neighbor_interface) == ("ap-south-7", "ETH0")
    assert neighbors["ge-0/0/19"].neighbor is None and neighbors["ge-0/0/19"].neighbor_chassis_id == "a8:3a:79:a9:c4:26"


async def test_interfaces_are_in_their_routing_instance_and_junos_s_own_are_left_out() -> None:
    platform, _ = junos("core")
    interfaces = {interface.name: interface for interface in await platform.interfaces()}
    # Not the packet engines' (pfe, pfh), the services' (jsrv), label switching's (lsi), or the private instances'.
    assert set(interfaces) == {"xe-0/0/0.0", "xe-0/0/1.0", "xe-0/0/46.0", "em0.0", "irb.0", "lo0.0", "lo0.1", "vme.0"}
    assert (interfaces["xe-0/0/46.0"].network_instance, interfaces["xe-0/0/46.0"].addresses) == ("Global", ["172.16.63.253/31"])
    assert (interfaces["lo0.1"].network_instance, interfaces["lo0.1"].addresses) == ("Global", ["172.16.1.1/32"])
    assert interfaces["vme.0"].network_instance == "mgmt_junos"
    # Junos's master instance is NetGPT's default. The loopback's link-local address names no network.
    assert (interfaces["lo0.0"].network_instance, interfaces["lo0.0"].addresses) == ("default", ["fd00::5c47:fd4c:bd1d:7b62:91c4/128"])
    assert interfaces["xe-0/0/0.0"].addresses == [] and interfaces["xe-0/0/0.0"].mode == "routed"


async def test_switch_ports_are_bridged_in_the_default_switch() -> None:
    platform, _ = junos("south")
    interfaces = {interface.name: interface for interface in await platform.interfaces()}
    port = interfaces["ge-0/0/22.0"]
    assert (port.mode, port.network_instance, port.oper_state) == ("bridged", "default-switch", "up")
    assert (interfaces["irb.10"].network_instance, interfaces["irb.10"].oper_state) == ("Global", "down")


async def test_the_unit_junos_gives_an_unconfigured_port_is_not_an_interface() -> None:
    platform, _ = junos("north")
    names = [interface.name for interface in await platform.interfaces()]
    assert not [name for name in names if name.endswith(".16386")]
    assert "ge-0/0/2.0" in names


async def test_a_port_in_an_aggregate_names_it_and_bridges_as_the_aggregate_does() -> None:
    platform, _ = junos("hq-core1")
    interfaces = {interface.name: interface for interface in await platform.interfaces()}
    member = interfaces["ge-0/0/7.0"]
    assert (member.aggregate, member.mode, member.network_instance, member.oper_state) == ("ae11", "bridged", None, "up")
    assert sorted(name for name, interface in interfaces.items() if interface.aggregate) == ["ge-0/0/7.0", "ge-0/0/8.0", "ge-0/0/9.0"]
    assert (interfaces["ae11.0"].aggregate, interfaces["ae11.0"].network_instance) == (None, "default-switch")
    assert interfaces["ge-0/0/0.0"].aggregate is None


async def test_a_virtual_gateway_address_is_the_device_s_own() -> None:
    platform, _ = junos("hq-core1")
    origins = {entry.ip_address: entry.origin for entry in await platform.arp_table()}
    # Both cores answer for .1 at the gateway MAC they share. A host's entry came from the other core over EVPN.
    assert (origins["10.10.110.1"], origins["10.10.120.1"]) == ("virtual-gateway", "virtual-gateway")
    assert origins["10.10.110.11"] == "static"


async def test_routes_come_from_an_instance_s_ipv4_and_ipv6_tables() -> None:
    platform, session = junos("south")
    routes = {route.prefix: route for route in await platform.routes("default")}
    assert session.asked == [
        "<get-route-information><table>inet.0</table></get-route-information>",
        "<get-route-information><table>inet6.0</table></get-route-information>",
    ]
    core = routes["fd00::5c47:fd4c:bd1d:7b62:91c4/128"]
    assert (core.protocol, core.active, core.metric, core.preference) == ("is-is", True, 10, 18)
    assert [(hop.address, hop.interface) for hop in core.next_hops] == [("fe80::3e08:cdff:fe5a:bb84", "xe-0/2/0.0")]
    own = routes["fd00::5c47:ffc4:2fb9:48e0:fbf2/128"]
    assert own.protocol == "direct" and [(hop.address, hop.interface) for hop in own.next_hops] == [(None, "lo0.0")]
    assert [hop.action for hop in routes["fe80::d281:c5ff:fe26:f4bb/128"].next_hops] == ["receive"]


async def test_a_vrf_s_routes_come_from_its_own_tables_and_an_address_on_a_down_interface_drops() -> None:
    platform, session = junos("south")
    routes = {route.prefix: route for route in await platform.routes("Global")}
    assert session.asked[0] == "<get-route-information><table>Global.inet.0</table></get-route-information>"
    assert set(routes) == {"172.16.1.11/32", "172.16.10.1/32"}
    assert [hop.action for hop in routes["172.16.10.1/32"].next_hops] == ["drop"]
    assert all(route.network_instance == "Global" for route in routes.values())


async def test_master_is_another_name_for_the_main_instance() -> None:
    platform, session = junos("south")
    assert await platform.routes("master")
    assert session.asked[0] == "<get-route-information><table>inet.0</table></get-route-information>"
    with pytest.raises(PlatformError, match="not a valid network instance"):
        await platform.routes("Global</table><table>inet.0")


async def test_bgp_sessions_say_who_each_peers_with_from_where_and_how_far_it_got() -> None:
    platform, _ = junos("south")
    [session] = await platform.bgp_sessions()
    assert (session.peer_address, session.peer_as, session.local_address, session.local_as) == (
        "fd00:ff01:1:1:3e08:cd0f:fc5a:bb80", 65001, "fd00:ff01:1:1:d281:c50f:fc26:f480", 65011
    )
    assert (session.state, session.flags, session.group, session.network_instance) == ("Idle", ["PeerInterfaceUnknown"], "Overlay", "default")
    assert (session.families, session.flaps, session.received_prefixes) == (["evpn"], 0, None)
    platform, _ = junos("core")
    assert [(session.state, session.peer_as) for session in await platform.bgp_sessions()] == [("Active", 65011), ("Active", 65012)]


async def test_a_session_says_the_router_id_its_peer_sent_and_its_description() -> None:
    platform, _ = junos("wan1")
    sessions = {session.peer_address: session for session in await platform.bgp_sessions()}
    carrier = sessions["100.64.1.0"]
    assert (carrier.peer_router_id, carrier.description, carrier.peer_as, carrier.group) == ("100.64.1.0", "carrier-a", 64500, "carrier")
    # An iBGP session to a loopback: the router ID is the peer's own loopback.
    assert (sessions["10.255.0.1"].peer_router_id, sessions["10.255.0.1"].description) == ("10.255.0.1", "hq-core1")


async def test_an_established_session_counts_each_prefix_once_where_it_arrived() -> None:
    reply = (JUNOS_FIXTURES / "core-bgp-established.xml").read_text()
    platform, _ = junos("core", Scripted(reply))
    south, north = await platform.bgp_sessions()
    # The TCP port is not part of the address.
    assert (south.peer_address, south.local_address) == ("fd00:ff01:1:1:d281:c50f:fc26:f480", "fd00:ff01:1:1:3e08:cd0f:fc5a:bb80")
    # Junos says None for no error.
    assert (south.state, south.flags, south.last_error) == ("Established", ["Sync"], None)
    # Each EVPN route is in bgp.evpn.0, where it arrived, and again in Global.evpn.0, which imported it.
    assert (south.received_prefixes, south.active_prefixes) == (1, 1)
    assert north.peer_as == 65012 and north.received_prefixes == 2
    # What each is sent is counted once too, where it is announced from.
    assert (south.sent_prefixes, north.sent_prefixes) == (5, 4)


def as_one_reply(device: str, ports: list[str]) -> str:
    """
    A device's replies for each of several ports, recorded one port at a time, as one
    reply for every port carries them: each reply's <physical-interface>, in one envelope.
    """
    replies = json.loads((JUNOS_FIXTURES / device / "replies.json").read_text())
    texts = [
        (JUNOS_FIXTURES / device / replies[
            f"<get-interface-information><extensive/><interface-name>{port}</interface-name></get-interface-information>"
        ]).read_text()
        for port in ports
    ]
    interfaces = [re.search(r"<physical-interface>.*</physical-interface>", text, re.DOTALL).group(0) for text in texts]
    return re.sub(r"<physical-interface>.*</physical-interface>", lambda _: "\n".join(interfaces), texts[0], flags=re.DOTALL)


async def test_counters_are_read_from_every_port_in_one_request() -> None:
    # Recorded from the enterprise lab's vJunos-switch: asked one port at a time, its 13 took 9 seconds,
    # and a poll stamped them all with when the last arrived.
    platform, session = junos("hq-core1")
    counters = {port.interface: port for port in await platform.interface_counters()}
    assert session.asked == ["<get-interface-information><extensive/></get-interface-information>"]
    # Its 46 other ports nobody configured, and Junos's own interfaces, aren't counted.
    assert set(counters) == {f"ge-0/0/{number}" for number in range(10)} | {"ae11", "ae12", "ae13"}
    edge = counters["ge-0/0/1"]
    assert (edge.speed_bps, edge.in_octets, edge.out_octets, edge.in_packets, edge.out_packets) == (
        10**9, 19824788, 920729583, 379040, 617826
    )
    assert (edge.in_errors, edge.out_errors, edge.in_discards, edge.out_discards, edge.carrier_transitions) == (0, 0, 0, 0, 1)


async def test_junos_evolved_counts_its_link_flaps_too() -> None:
    # Only the extensive level has them on Junos Evolved: statistics with detail has the errors without them.
    counters = {port.interface: port for port in await junos("wan1")[0].interface_counters()}
    assert len(counters) == 12
    assert (counters["et-0/0/0"].speed_bps, counters["et-0/0/0"].carrier_transitions) == (4 * 10**11, 1)


async def test_a_real_switch_s_counters_come_from_the_same_fields() -> None:
    # The EX4400 was recorded when the driver asked one port at a time.
    reply = as_one_reply("south", ["ge-0/0/19", "ge-0/0/22", "ge-0/0/23", "xe-0/2/0"])
    counters = {port.interface: port for port in await junos("south", Scripted(reply))[0].interface_counters()}
    assert set(counters) == {"ge-0/0/19", "ge-0/0/22", "ge-0/0/23", "xe-0/2/0"}
    uplink = counters["xe-0/2/0"]
    assert (uplink.speed_bps, uplink.in_octets, uplink.out_octets, uplink.in_packets, uplink.out_packets) == (
        10**10, 487146091, 1186590941, 3466444, 10247703
    )
    assert (uplink.in_errors, uplink.in_discards, uplink.carrier_transitions) == (0, 0, 1)
    assert counters["ge-0/0/19"].speed_bps == 10**9


async def test_a_configured_port_that_is_down_is_counted_and_one_nobody_configured_is_not() -> None:
    def port(name: str, admin: str, oper: str, unit: str) -> str:
        return (
            f"<physical-interface><name>{name}</name><admin-status>{admin}</admin-status><oper-status>{oper}</oper-status>"
            "<traffic-statistics><input-bytes>0</input-bytes><output-bytes>0</output-bytes><input-packets>0</input-packets>"
            f"<output-packets>0</output-packets></traffic-statistics><logical-interface><name>{name}{unit}</name>"
            "</logical-interface></physical-interface>"
        )

    reply = (
        '<rpc-reply><interface-information>'
        + port("ge-0/0/1", "up", "down", ".0")  # configured, and its cable pulled
        + port("ge-0/0/2", "down", "down", ".16386")  # disabled
        + port("ge-0/0/3", "up", "down", ".16386")  # nobody configured it
        + port("ge-0/0/4", "up", "up", ".16386")  # nobody configured it, but something is plugged in
        + "</interface-information></rpc-reply>"
    )
    counters = await junos("south", Scripted(reply))[0].interface_counters()
    assert [(port.interface, port.oper_state) for port in counters] == [
        ("ge-0/0/1", "down"), ("ge-0/0/2", "down"), ("ge-0/0/4", "up")
    ]


async def test_mac_and_arp_entries_name_the_logical_interface() -> None:
    platform, _ = junos("south")
    macs = {entry.mac: entry for entry in await platform.mac_table()}
    assert (macs["a8:3a:79:a9:c0:c0"].interface, macs["a8:3a:79:a9:c0:c0"].network_instance) == ("ge-0/0/22.0", "default-switch")
    assert {entry.entry_type for entry in macs.values()} == {"dynamic"}
    platform, _ = junos("core")
    arp = {(entry.interface, entry.ip_address): entry for entry in await platform.arp_table()}
    assert ("xe-0/0/46.0", "172.16.63.252") in arp and ("vme.0", "192.0.2.1") in arp
    # The QFX's internal network (em2.32768, in a private instance) is Junos's own business.
    assert not [interface for interface, _ in arp if interface.startswith("em2")]


async def test_the_driver_applies_the_pipes_junos_s_command_rpc_ignores() -> None:
    platform, session = junos("south")
    matched = await platform.show("show bgp summary | match peer")
    assert session.asked[-1] == '<command format="text">show bgp summary</command>'
    assert matched.output.splitlines() == [
        "Groups: 1 Peers: 1 Down peers: 1",
        "Peer                     AS      InPkt     OutPkt    OutQ   Flaps Last Up/Dwn State|#Active/Received/Accepted/Damped...",
    ]
    assert matched.command == "show bgp summary | match peer"
    excepted = (await platform.show("show bgp summary | except peer | last 1")).output
    assert excepted.startswith("fd00:ff01:1:1:3e08:cd0f:fc5a:bb80") and excepted.rstrip().endswith("Idle")
    assert (await platform.show("show bgp summary | count")).output == "Count: 8 lines"
    with pytest.raises(PlatformError, match="only \\| display xml and \\| display json"):
        await platform.show("show bgp summary | display set")


async def test_a_command_junos_lacks_fails_with_examples_of_ones_it_has() -> None:
    platform, _ = junos("south")
    # Some commands Junos lacks come back as an empty reply rather than an error.
    with pytest.raises(PlatformError, match="returned nothing for 'show ip route'") as nothing:
        await platform.show("show ip route")
    assert CLI_HINT in str(nothing.value)
    with pytest.raises(PlatformError, match="syntax error, expecting <command>: bogus") as rejected:
        await platform.show("show bogus")
    assert CLI_HINT in str(rejected.value)


async def test_an_rpc_error_fails_the_query_but_a_warning_does_not() -> None:
    reply = """<rpc-reply xmlns="urn:ietf:params:xml:ns:netconf:base:1.0"><rpc-error>
      <error-severity>{severity}</error-severity><error-message>License key missing; requires 'bgp' license</error-message>
    </rpc-error><bgp-information/></rpc-reply>"""
    platform, _ = junos("core", Scripted(reply.format(severity="warning")))
    assert await platform.bgp_sessions() == []
    platform, _ = junos("core", Scripted(reply.format(severity="error")))
    with pytest.raises(PlatformError, match="core: License key missing"):
        await platform.bgp_sessions()


# How Junos Evolved (26.2, a PTX router) answers a query whose daemon nothing configured has started.
NOT_RUNNING = """<rpc-reply xmlns="urn:ietf:params:xml:ns:netconf:base:1.0"><rpc-error>
<error-type>protocol</error-type><error-tag>operation-failed</error-tag><error-severity>error</error-severity>
<error-message>
the {subsystem} subsystem is not running
</error-message>
</rpc-error></rpc-reply>"""


async def test_lldp_that_junos_evolved_isn_t_running_is_said_in_plain_words() -> None:
    platform, _ = junos("edge", Scripted(NOT_RUNNING.format(subsystem="l2cpd-service")))
    with pytest.raises(PlatformError, match=r"^edge: LLDP isn't running \(Junos says its l2cpd-service"):
        await platform.lldp_neighbors()


async def test_a_junos_evolved_router_that_bridges_nothing_has_an_empty_mac_table() -> None:
    platform, _ = junos("edge", Scripted(NOT_RUNNING.format(subsystem="l2-learning")))
    assert await platform.mac_table() == []
    # Another subsystem's absence is still the query's failure.
    platform, _ = junos("edge", Scripted(NOT_RUNNING.format(subsystem="l2cpd-service")))
    with pytest.raises(PlatformError, match="edge: the l2cpd-service subsystem is not running"):
        await platform.mac_table()


# How Junos answers an OSPF query in an instance that runs no OSPF: output, not an error.
OSPF_NOT_RUNNING = (
    '<rpc-reply xmlns="urn:ietf:params:xml:ns:netconf:base:1.0"><output>OSPF instance is not running</output></rpc-reply>'
)


async def test_ospf_interfaces_say_each_setting_both_ends_of_a_link_must_agree_on() -> None:
    # hq-core1, a vJunos-switch: a reference bandwidth of 100G makes each 1G port cost 100.
    platform, _ = junos("hq-core1")
    interfaces = {interface.interface: interface for interface in await platform.ospf_interfaces()}
    assert sorted(interfaces) == ["ge-0/0/0.0", "ge-0/0/1.0", "ge-0/0/2.0", "ge-0/0/3.0", "ge-0/0/4.0", "lo0.0"]
    to_core2 = interfaces["ge-0/0/0.0"]
    assert (to_core2.network_instance, to_core2.router_id, to_core2.area, to_core2.area_type) == (
        "default", "10.255.0.1", "0.0.0.0", "normal",
    )
    assert (to_core2.address, to_core2.network_type, to_core2.state) == ("10.254.0.0/31", "point-to-point", "point-to-point")
    assert (to_core2.cost, to_core2.hello_interval, to_core2.dead_interval, to_core2.mtu, to_core2.neighbors) == (
        100, 10, 40, 9178, 1,
    )
    assert (to_core2.authentication, to_core2.keychain, to_core2.passive) == ("none", None, False)
    # A point-to-point link elects no designated router; Junos says 0.0.0.0.
    assert to_core2.designated_router is None
    loopback = interfaces["lo0.0"]
    assert (loopback.passive, loopback.address, loopback.network_type, loopback.state) == (
        True, "10.255.0.1/32", "broadcast", "dr-other",
    )


async def test_an_md5_key_and_a_keychain_s_algorithm_are_each_how_an_interface_authenticates() -> None:
    # wan2 was recorded with MD5 on its link to hq-core2 (a key of its own), and a keychain on a spare port.
    platform, _ = junos("wan2")
    interfaces = {interface.interface: interface for interface in await platform.ospf_interfaces()}
    assert {name: (interface.authentication, interface.keychain) for name, interface in interfaces.items()} == {
        "et-0/0/0.0": ("none", None),
        "et-0/0/1.0": ("md5", None),
        "et-0/0/3.0": ("none", None),
        "et-0/0/4.0": ("hmac-sha2-256", "netgpt-test"),
        "lo0.0": ("none", None),
    }
    # Its adjacency with hq-core2 is gone, and so is the neighbor.
    assert interfaces["et-0/0/1.0"].neighbors == 0
    assert [neighbor.router_id for neighbor in await platform.ospf_neighbors()] == ["10.255.0.1"]


async def test_stub_and_nssa_areas_are_read_from_each_interface() -> None:
    # Two spare ports, each in an area of its own, with nothing on the far end: each is its network's DR.
    platform, _ = junos("wan2")
    interfaces = {interface.interface: interface for interface in await platform.ospf_interfaces()}
    assert {name: (interface.area, interface.area_type) for name, interface in interfaces.items()} == {
        "et-0/0/0.0": ("0.0.0.0", "normal"),
        "et-0/0/1.0": ("0.0.0.0", "normal"),
        "et-0/0/3.0": ("0.0.0.9", "stub"),
        "et-0/0/4.0": ("0.0.0.10", "nssa"),
        "lo0.0": ("0.0.0.0", "normal"),
    }
    spare = interfaces["et-0/0/3.0"]
    assert (spare.network_type, spare.state, spare.designated_router) == ("broadcast", "designated-router", "10.255.0.22")


async def test_ospf_neighbors_say_their_instance_and_how_long_each_adjacency_has_been_full() -> None:
    platform, session = junos("hq-core1")
    neighbors = await platform.ospf_neighbors()
    assert session.asked == ["<get-ospf-neighbor-information><extensive/><instance>all</instance></get-ospf-neighbor-information>"]
    assert {(neighbor.interface, neighbor.router_id, neighbor.address, neighbor.state) for neighbor in neighbors} == {
        ("ge-0/0/0.0", "10.255.0.2", "10.254.0.1", "full"),
        ("ge-0/0/1.0", "10.255.0.11", "10.254.0.3", "full"),
        ("ge-0/0/2.0", "10.255.0.12", "10.254.0.5", "full"),
        ("ge-0/0/3.0", "10.255.0.21", "10.254.0.11", "full"),
        ("ge-0/0/4.0", "10.255.0.22", "10.254.0.13", "full"),
    }
    assert {(neighbor.network_instance, neighbor.area) for neighbor in neighbors} == {("default", "0.0.0.0")}
    reply = (JUNOS_FIXTURES / "hq-core1" / session.replies[session.asked[0]]).read_text()
    adjacent = [int(seconds) for seconds in re.findall(r'<neighbor-adjacency-time junos:seconds="(\d+)"', reply)]
    assert [neighbor.uptime_seconds for neighbor in neighbors] == adjacent
    to_core2 = neighbors[0]
    assert (to_core2.priority, to_core2.dead_seconds, to_core2.state_changes) == (128, 36, None)


async def test_a_router_that_runs_no_ospf_has_no_ospf_interfaces_or_neighbors() -> None:
    platform, _ = junos("edge", Scripted(OSPF_NOT_RUNNING))
    assert await platform.ospf_interfaces() == []
    assert await platform.ospf_neighbors() == []


class Answering:
    """A NETCONF session that answers the RPCs it is given replies for, and any other as an instance with no OSPF."""

    def __init__(self, replies: dict[str, str]) -> None:
        self.replies = replies
        self.asked: list[str] = []

    async def open(self) -> None:
        pass

    async def rpc(self, body: str) -> str:
        self.asked.append(body)
        return self.replies.get(body, OSPF_NOT_RUNNING)

    async def close(self) -> None:
        pass


async def test_ospf_is_asked_in_each_vrf_but_not_in_junos_s_own_instances_or_its_management_one() -> None:
    # The QFX core has a VRF, Global, beside the main instance, Junos's private ones, and mgmt_junos.
    recorded = NetconfReplay("core")
    instances = "<get-instance-information><detail/></get-instance-information>"
    in_global = "<instance>Global</instance>"
    hq = NetconfReplay("hq-core1")
    session = Answering({
        instances: await recorded.rpc(instances),
        f"<get-ospf-interface-information><detail/>{in_global}</get-ospf-interface-information>":
            await hq.rpc("<get-ospf-interface-information><detail/></get-ospf-interface-information>"),
        f"<get-ospf-overview-information>{in_global}</get-ospf-overview-information>":
            await hq.rpc("<get-ospf-overview-information></get-ospf-overview-information>"),
    })
    platform, _ = junos("core", session)
    interfaces = await platform.ospf_interfaces()
    assert session.asked == [
        instances,
        "<get-ospf-interface-information><detail/></get-ospf-interface-information>",
        f"<get-ospf-interface-information><detail/>{in_global}</get-ospf-interface-information>",
        f"<get-ospf-overview-information>{in_global}</get-ospf-overview-information>",
    ]
    assert {interface.network_instance for interface in interfaces} == {"Global"}
    assert len(interfaces) == 6


async def test_the_recorded_routers_ospf_view_names_wan2_s_md5_and_draws_the_edge_routers_it_can_t_read() -> None:
    names = ["hq-core1", "hq-core2", "wan1", "wan2"]
    interfaces, ospf, heard = [], [], []
    for name in names:
        platform, _ = junos(name)
        interfaces += await platform.interfaces()
        ospf += await platform.ospf_interfaces()
        heard += await platform.ospf_neighbors()
    devices = [DeviceInfo(name=name, platform="juniper_junos", host="192.0.2.1") for name in names]
    graph = build_ospf(devices, interfaces, ospf, heard, [])
    # The c8000v edge routers are outside the inventory; each core hears both.
    assert {node.id: node.kind for node in graph.nodes if node.kind != "device"} == {
        "10.255.0.11": "neighbor", "10.255.0.12": "neighbor", "10.99.9.0/30": "subnet", "10.99.10.0/30": "subnet",
    }
    assert sorted(link.id for link in graph.links if "10.255.0.1" in link.id) == [
        "10.255.0.11--hq-core1:ge-0/0/1.0", "10.255.0.11--hq-core2:ge-0/0/1.0",
        "10.255.0.12--hq-core1:ge-0/0/2.0", "10.255.0.12--hq-core2:ge-0/0/2.0",
    ]
    problems = {link.id: link.problems for link in graph.links if link.problems}
    assert problems == {
        "hq-core2:ge-0/0/4.0--wan2:et-0/0/1.0": [
            "The authentication types differ: none at hq-core2 ge-0/0/4.0, md5 at wan2 et-0/0/1.0.",
            "Of the other 14 OSPF interfaces that aren't passive, 13 have authentication type none and 1 has hmac-sha2-256.",
            "hq-core2 doesn't hear wan2 on ge-0/0/4.0.",
            "wan2 doesn't hear hq-core2 on et-0/0/1.0.",
        ]
    }


class Quiet:
    """Stands in for SshLogin and its NETCONF channel: says hello or not, then never answers."""

    def __init__(self, hello: bool) -> None:
        self.hello = hello

    async def connection(self) -> Quiet:
        return self

    async def open_session(self, subsystem: str, encoding: str) -> tuple[Quiet, Quiet, None]:
        return self, self, None

    def write(self, data: str) -> None:
        pass

    async def readuntil(self, separator: str) -> str:
        if self.hello:
            self.hello = False
            return f"<hello/>{separator}"
        await asyncio.sleep(10)
        return separator

    async def close(self) -> None:
        pass


async def test_a_netconf_session_that_goes_quiet_says_what_it_waited_for(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("netgpt.platforms.junos.TIMEOUT", 0.05)
    session = NetconfOverSsh(Device(name="core", host="192.0.2.1", platform="juniper_junos", credentials="lab"),
                             Credentials(username="netgpt", password_env="UNUSED"))
    session._login = Quiet(hello=False)  # type: ignore[assignment]
    with pytest.raises(PlatformError, match="^core: logged in, but NETCONF sent no hello within 0.05 seconds.$"):
        await session.rpc("<get-software-information/>")
    session._login = Quiet(hello=True)  # type: ignore[assignment]
    with pytest.raises(PlatformError, match="^core: no NETCONF reply within 0.05 seconds.$"):
        await session.rpc("<get-software-information/>")


@pytest.mark.parametrize(
    "command",
    ["show route table inet6.0", "show bgp summary | match Idle", "show interfaces terse | except down | count", "sh lldp neighbors"],
)
def test_junos_allows_read_only(command: str) -> None:
    assert JUNIPER_JUNOS.check(command) == command


@pytest.mark.parametrize(
    "command",
    [
        "request system reboot",
        "configure",
        "show configuration | save /var/tmp/x",
        "show log messages | request message all message hi",
        "show version\nrequest system halt",
        "file delete /var/tmp/x",
    ],
)
def test_junos_refuses_writes_and_chaining(command: str) -> None:
    with pytest.raises(GuardError):
        JUNIPER_JUNOS.check(command)


def test_a_login_takes_exactly_one_secret() -> None:
    with pytest.raises(ValueError, match="exactly one of password_env, password_file, or ssh_key_file"):
        Credentials(username="netgpt", password_env="X", ssh_key_file=Path("key"))
    with pytest.raises(ValueError, match="exactly one"):
        Credentials(username="netgpt")


def test_an_ssh_key_readable_by_others_is_refused_and_a_key_login_has_no_password(tmp_path: Path) -> None:
    key = tmp_path / "netgpt_ed25519"
    key.write_text("not really a key")
    key.chmod(0o644)
    (tmp_path / "inventory.yml").write_text(
        "credentials: {key: {username: netgpt, ssh_key_file: netgpt_ed25519}}\n"
        "devices: [{name: core, host: 192.0.2.21, platform: juniper_junos, credentials: key, known_hosts: known_hosts}]\n"
    )
    inventory = Inventory.load(tmp_path / "inventory.yml")
    device = inventory.get("core")
    credentials = inventory.credentials_for(device)
    # Paths in the inventory resolve against its own folder.
    assert (credentials.ssh_key_file, device.known_hosts) == (key, tmp_path / "known_hosts")
    with pytest.raises(InventoryError, match="chmod 600"):
        credentials.ssh_key()
    key.chmod(0o600)
    assert credentials.ssh_key() == key
    with pytest.raises(InventoryError, match="uses an SSH key"):
        credentials.password()
