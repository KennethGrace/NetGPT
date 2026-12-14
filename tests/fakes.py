"""
Fakes shared by the tests: a platform that answers from canned data, a transport
that replays recorded SR Linux responses, an Ollama server that streams scripted
replies, and an OpenID Connect issuer that signs tokens.
"""

from __future__ import annotations

import asyncio
import base64
import functools
import hashlib
import itertools
import json
import re
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import parse_qsl, urlencode, urlsplit

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

from netgpt.guard import NOKIA_SRLINUX
from netgpt.platforms import Platform, PlatformError
from netgpt.inventory import Credentials, Device
from netgpt.platforms.junos import JunosPlatform
from netgpt.platforms.nxos import NxosPlatform, Reply
from netgpt.platforms.srlinux import SRLinuxPlatform
from netgpt.roles import OPERATOR
from netgpt.primitives import (
    ArpEntry,
    DeviceError,
    DeviceInfo,
    Interface,
    InterfaceCounters,
    LldpNeighbor,
    MacEntry,
    NextHop,
    OspfInterface,
    OspfNeighbor,
    PingResult,
    QueueCounters,
    Route,
    SystemInfo,
)
from netgpt.topology import Topology, build_ospf, build_topology

FIXTURES = Path(__file__).parent / "fixtures" / "srlinux"


def replay(fixtures: dict[str, str]) -> tuple[httpx.MockTransport, list[str]]:
    """
    Answer each SR Linux JSON-RPC request with the fixture whose key prefixes its
    CLI command or YANG path. Returns the transport and the list of requests made.
    """
    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        command = json.loads(request.content)["params"]["commands"][0]
        key = command["path"] if isinstance(command, dict) else command
        requests.append(key)
        name = next(fixture for prefix, fixture in fixtures.items() if key.startswith(prefix))
        return httpx.Response(200, json=json.loads((FIXTURES / name).read_text()))

    return httpx.MockTransport(handler), requests


JUNOS_FIXTURES = Path(__file__).parent / "fixtures" / "junos"
NXOS_FIXTURES = Path(__file__).parent / "fixtures" / "nxos"


class CommandReplay:
    """Answers each CLI command with the reply recorded for it on an NX-OS device, and keeps what was asked."""

    def __init__(self, device: str) -> None:
        self.folder = NXOS_FIXTURES / device
        self.replies: dict[str, dict[str, Any]] = json.loads((self.folder / "replies.json").read_text())
        self.asked: list[str] = []

    async def open(self) -> None:
        pass

    async def run(self, command: str) -> Reply:
        self.asked.append(command)
        reply = self.replies[command]
        return Reply(reply["status"], (self.folder / reply["file"]).read_text())

    async def close(self) -> None:
        pass


class RecordedNexus(NxosPlatform):
    """An NX-OS switch that answers from its recorded replies, for an engine to read."""

    def __init__(self, device: Device, credentials: Credentials, session: Any = None) -> None:
        super().__init__(device, credentials, session=session or CommandReplay(device.name))


class NetconfReplay:
    """A NETCONF session that answers each RPC with the reply recorded for it on a Junos device, and keeps what was asked."""

    def __init__(self, device: str) -> None:
        self.folder = JUNOS_FIXTURES / device
        self.replies: dict[str, str] = json.loads((self.folder / "replies.json").read_text())
        self.asked: list[str] = []

    async def open(self) -> None:
        pass

    async def rpc(self, body: str) -> str:
        self.asked.append(body)
        return (self.folder / self.replies[body]).read_text()

    async def close(self) -> None:
        pass


# The containerlab lab, and the responses recorded from each of its devices (by the
# path each query asks for).
LAB = [
    DeviceInfo(name="spine1", platform="nokia_srlinux", host="172.20.20.11", role="spine"),
    DeviceInfo(name="leaf1", platform="nokia_srlinux", host="172.20.20.21", role="leaf"),
    DeviceInfo(name="leaf2", platform="nokia_srlinux", host="172.20.20.22", role="leaf"),
    DeviceInfo(name="switch1", platform="nokia_srlinux", host="172.20.20.41", role="access"),
]
TABLES = {
    "/system/lldp": "lldp.json",
    "/interface[name=*]/subinterface[index=*]/ipv4/arp": "arp.json",
    "/interface[name=*]/subinterface[index=*]/type": "interfaces.json",
    "/network-instance[name=*]/bridge-table": "mac_table.json",
    "/network-instance[name=default]/route-table": "route_table.json",
}
RECORDED = {device.name: {path: f"lab/{device.name}/{name}" for path, name in TABLES.items()} for device in LAB}


class RecordedLab(NamedTuple):
    """Every lab device's tables, as the SR Linux driver parses them."""

    neighbors: list[LldpNeighbor]
    arp: list[ArpEntry]
    macs: list[MacEntry]
    interfaces: list[Interface]
    routes: dict[str, list[Route]]

    def topology(self, is_management: Any, devices: list[DeviceInfo] = LAB) -> Topology:
        return build_topology(devices, self.neighbors, self.arp, [], is_management, self.macs, self.interfaces)


async def recorded_lab() -> RecordedLab:
    """
    Every lab device's LLDP, ARP, MAC, and routing tables and interfaces, parsed by
    the real SR Linux driver from recorded responses. Needs NETGPT_TEST_PASSWORD set
    to anything.
    """
    credentials = Credentials(username="admin", password_env="NETGPT_TEST_PASSWORD")
    lab = RecordedLab([], [], [], [], {})
    for info in LAB:
        transport, _ = replay(RECORDED[info.name])
        device = Device(name=info.name, host=info.host, platform=info.platform, credentials="lab")
        async with SRLinuxPlatform(device, credentials, transport=transport) as platform:
            lab.neighbors.extend(await platform.lldp_neighbors())
            lab.arp.extend(await platform.arp_table())
            lab.macs.extend(await platform.mac_table())
            lab.interfaces.extend(await platform.interfaces())
            lab.routes[info.name] = await platform.routes("default")
    return lab


# The enterprise lab's HQ campus (lab/enterprise/): two Junos cores (vJunos-switch) as an EVPN multihoming pair, and
# three SR Linux access switches, each on an ESI-LAG to both cores. The cores' replies are in fixtures/junos.
HQ = [
    DeviceInfo(name="hq-core1", platform="juniper_junos", host="172.20.22.11", role="core"),
    DeviceInfo(name="hq-core2", platform="juniper_junos", host="172.20.22.12", role="core"),
    DeviceInfo(name="hq-acc1", platform="nokia_srlinux", host="172.20.22.13", role="access"),
    DeviceInfo(name="hq-acc2", platform="nokia_srlinux", host="172.20.22.14", role="access"),
    DeviceInfo(name="hq-acc3", platform="nokia_srlinux", host="172.20.22.15", role="access"),
]
HQ_TABLES = {path: name for path, name in TABLES.items() if "route-table" not in path}


async def recorded_hq() -> RecordedLab:
    """
    HQ's LLDP, ARP, and MAC tables and interfaces, parsed by the real Junos and SR
    Linux drivers from recorded replies. Needs NETGPT_TEST_PASSWORD set to anything.
    """
    credentials = Credentials(username="admin", password_env="NETGPT_TEST_PASSWORD")
    hq = RecordedLab([], [], [], [], {})
    for info in HQ:
        device = Device(name=info.name, host=info.host, platform=info.platform, credentials="lab")
        platform: Platform
        if info.platform == "juniper_junos":
            platform = JunosPlatform(device, credentials, session=NetconfReplay(info.name))
        else:
            transport, _ = replay({path: f"enterprise/{info.name}/{name}" for path, name in HQ_TABLES.items()})
            platform = SRLinuxPlatform(device, credentials, transport=transport)
        async with platform:
            hq.neighbors.extend(await platform.lldp_neighbors())
            hq.arp.extend(await platform.arp_table())
            hq.macs.extend(await platform.mac_table())
            hq.interfaces.extend(await platform.interfaces())
    return hq


# The WAN lab (lab/wan/): three sites joined by OSPF, and the responses recorded from each of its devices.
WAN = [
    DeviceInfo(name="hq-core", platform="nokia_srlinux", host="172.20.21.11", role="core"),
    DeviceInfo(name="hq-dc", platform="nokia_srlinux", host="172.20.21.12", role="datacenter"),
    DeviceInfo(name="hq-sw1", platform="nokia_srlinux", host="172.20.21.13", role="access"),
    DeviceInfo(name="branch", platform="nokia_srlinux", host="172.20.21.31", role="branch"),
    DeviceInfo(name="ops-core", platform="nokia_srlinux", host="172.20.21.21", role="core"),
    DeviceInfo(name="ops-dc", platform="nokia_srlinux", host="172.20.21.22", role="datacenter"),
]
WAN_TABLES = TABLES | {"/network-instance[name=*]/protocols/ospf": "ospf.json", "/system/name": "system.json"}
RECORDED_WAN = {device.name: {path: f"wan/{device.name}/{name}" for path, name in WAN_TABLES.items()} for device in WAN}


class RecordedWan(NamedTuple):
    """Every WAN lab device's LLDP, interfaces, OSPF, and routes, as the SR Linux driver parses them."""

    neighbors: list[LldpNeighbor]
    interfaces: list[Interface]
    ospf_interfaces: list[OspfInterface]
    ospf_neighbors: list[OspfNeighbor]
    routes: dict[str, list[Route]]

    def ospf(self, errors: list[DeviceError] | None = None) -> Topology:
        return build_ospf(WAN, self.interfaces, self.ospf_interfaces, self.ospf_neighbors, errors or [])


async def recorded_wan() -> RecordedWan:
    """
    The WAN lab's tables, parsed by the real SR Linux driver from recorded responses.
    Needs NETGPT_TEST_PASSWORD set to anything.
    """
    credentials = Credentials(username="admin", password_env="NETGPT_TEST_PASSWORD")
    wan = RecordedWan([], [], [], [], {})
    for info in WAN:
        transport, _ = replay(RECORDED_WAN[info.name])
        device = Device(name=info.name, host=info.host, platform=info.platform, credentials="lab")
        async with SRLinuxPlatform(device, credentials, transport=transport) as platform:
            wan.neighbors.extend(await platform.lldp_neighbors())
            wan.interfaces.extend(await platform.interfaces())
            wan.ospf_interfaces.extend(await platform.ospf_interfaces())
            wan.ospf_neighbors.extend(await platform.ospf_neighbors())
            wan.routes[info.name] = await platform.routes("default")
    return wan


class SwitchedNetwork:
    """
    A small routed network with a layer 2 switch in it, as the devices would report it:

        r0 (e1/1) ── (e1/49) r1 (e1/1) ── (e1/1) sw1 (e1/2) ── 10.1.0.2
                                                     (e1/3) ── 10.1.0.3

    r0 and r1 share 10.0.0.0/31; r1 routes 10.1.0.0/24, which sw1 bridges (in 'lan')
    out to the two hosts. Hosts don't speak LLDP, so only ARP on r1 and sw1's MAC
    table say where they are.
    """

    HOST2, HOST3 = "10.1.0.2", "10.1.0.3"
    MAC2, MAC3, R1_MAC = "AA:00:00:00:00:02", "AA:00:00:00:00:03", "1A:00:00:00:01:01"

    def __init__(self) -> None:
        self.devices = [
            DeviceInfo(name="r0", platform="nokia_srlinux", host="172.20.20.10", role="spine"),
            DeviceInfo(name="r1", platform="nokia_srlinux", host="172.20.20.20", role="leaf"),
            DeviceInfo(name="sw1", platform="nokia_srlinux", host="172.20.20.40", role="access"),
        ]
        self.neighbors = [
            LldpNeighbor(device="r0", interface="ethernet-1/1", neighbor="r1", neighbor_interface="ethernet-1/49"),
            LldpNeighbor(device="r1", interface="ethernet-1/49", neighbor="r0", neighbor_interface="ethernet-1/1"),
            LldpNeighbor(device="r1", interface="ethernet-1/1", neighbor="sw1", neighbor_interface="ethernet-1/1"),
            LldpNeighbor(device="sw1", interface="ethernet-1/1", neighbor="r1", neighbor_interface="ethernet-1/1"),
        ]
        self.arp = [
            ArpEntry(device="r0", interface="ethernet-1/1.0", ip_address="10.0.0.1", mac="1A:00:00:00:01:49"),
            ArpEntry(device="r1", interface="ethernet-1/49.0", ip_address="10.0.0.0", mac="1A:00:00:00:00:01"),
            ArpEntry(device="r1", interface="ethernet-1/1.0", ip_address=self.HOST2, mac=self.MAC2),
            ArpEntry(device="r1", interface="ethernet-1/1.0", ip_address=self.HOST3, mac=self.MAC3),
        ]
        self.macs = [
            MacEntry(device="sw1", network_instance="lan", mac=self.R1_MAC, interface="ethernet-1/1.0", entry_type="learnt"),
            MacEntry(device="sw1", network_instance="lan", mac=self.MAC2, interface="ethernet-1/2.0", entry_type="learnt"),
            MacEntry(device="sw1", network_instance="lan", mac=self.MAC3, interface="ethernet-1/3.0", entry_type="learnt"),
        ]
        self.interfaces = [
            Interface(device="r0", name="ethernet-1/1.0", network_instance="default", mode="routed", addresses=["10.0.0.0/31"]),
            Interface(device="r1", name="ethernet-1/49.0", network_instance="default", mode="routed", addresses=["10.0.0.1/31"]),
            Interface(device="r1", name="ethernet-1/1.0", network_instance="default", mode="routed", addresses=["10.1.0.1/24"]),
            *(
                Interface(device="sw1", name=f"ethernet-1/{port}.0", network_instance="lan", mode="bridged")
                for port in (1, 2, 3)
            ),
        ]

        def route(device: str, prefix: str, protocol: str, hop: NextHop) -> Route:
            return Route(device=device, network_instance="default", prefix=prefix, protocol=protocol, next_hops=[hop])

        self.routes = {
            "r0": [
                route("r0", "10.0.0.0/31", "local", NextHop(interface="ethernet-1/1.0")),
                route("r0", "10.0.0.0/32", "host", NextHop(action="receive")),
                route("r0", "10.1.0.0/24", "static", NextHop(address="10.0.0.1")),
            ],
            "r1": [
                route("r1", "10.0.0.0/31", "local", NextHop(interface="ethernet-1/49.0")),
                route("r1", "10.0.0.1/32", "host", NextHop(action="receive")),
                route("r1", "10.1.0.0/24", "local", NextHop(interface="ethernet-1/1.0")),
                route("r1", "10.1.0.1/32", "host", NextHop(action="receive")),
                route("r1", "0.0.0.0/0", "static", NextHop(address="10.0.0.0")),
            ],
        }

    def topology(self, is_management: Any) -> Topology:
        return build_topology(self.devices, self.neighbors, self.arp, [], is_management, self.macs, self.interfaces)


class FakePlatform(Platform):
    """
    Answers from canned data: each device is cabled to spine1 (outside the
    inventory) on ethernet-1/49, with one host behind ethernet-1/1 and a default
    route toward spine1. A device named 'broken' fails like an unreachable device.
    """

    policy = NOKIA_SRLINUX
    management_interfaces = re.compile(r"^mgmt\d+$")
    commands_run: list[str] = []
    pings: list[tuple[str, str, int, str]] = []
    counter_reads: dict[str, int] = {}
    table_reads: list[tuple[str, str]] = []
    # When every device last started; a test sets it to restart them.
    booted = datetime(2026, 12, 1, tzinfo=UTC)

    async def _run_checked_cli(self, command: str) -> str:
        FakePlatform.commands_run.append(command)
        return f"{self.device.name}: ran {command}"

    async def system(self) -> list[SystemInfo]:
        # Up an hour, and 30 seconds longer each read after the first, as a device polled every 30 seconds would be.
        reads = FakePlatform.table_reads.count((self.device.name, "system"))
        FakePlatform.table_reads.append((self.device.name, "system"))
        if self.device.name == "broken":
            raise PlatformError("broken: connection refused")
        return [SystemInfo(
            device=self.device.name, hostname=self.device.name, model="7220 IXR-D2L", os="SR Linux", version="v25.10.5",
            serial="Sim Serial No.", booted=FakePlatform.booted, uptime_seconds=3600 + 30 * reads,
        )]

    async def lldp_neighbors(self) -> list[LldpNeighbor]:
        FakePlatform.table_reads.append((self.device.name, "lldp_neighbors"))
        if self.device.name == "broken":
            raise PlatformError("broken: connection refused")
        return [LldpNeighbor(device=self.device.name, interface="ethernet-1/49", neighbor="spine1")]

    async def arp_table(self) -> list[ArpEntry]:
        FakePlatform.table_reads.append((self.device.name, "arp_table"))
        if self.device.name == "broken":
            raise PlatformError("broken: connection refused")
        host = {"leaf1": "198.51.100.11", "leaf2": "198.51.100.12"}[self.device.name]
        return [ArpEntry(device=self.device.name, interface="ethernet-1/1.0", ip_address=host, mac="02:00:00:00:00:01")]

    async def interface_counters(self) -> list[InterfaceCounters]:
        """
        Each read finds 37,500,000 more octets in and 3,750,000 more out on ethernet-1/1, a
        1G port, and two more errors in: 10 and 1 Mbit/s when the reads are 30 seconds apart.
        """
        if self.device.name == "broken":
            raise PlatformError("broken: connection refused")
        reads = FakePlatform.counter_reads[self.device.name] = FakePlatform.counter_reads.get(self.device.name, 0) + 1
        return [
            InterfaceCounters(
                device=self.device.name,
                interface="ethernet-1/1",
                oper_state="up",
                speed_bps=10**9,
                in_octets=reads * 37_500_000,
                out_octets=reads * 3_750_000,
                in_packets=reads * 25_000,
                out_packets=reads * 2_500,
                in_errors=reads * 2,
                out_errors=0,
                in_discards=0,
                out_discards=0,
                carrier_transitions=1,
            )
        ]

    async def ping(self, destination: str, count: int, network_instance: str) -> PingResult:
        """Every network's .1 and .2 answer; nothing else does."""
        if self.device.name == "broken":
            raise PlatformError("broken: connection refused")
        FakePlatform.pings.append((self.device.name, destination, count, network_instance))
        received = count if destination.rsplit(".", 1)[-1] in ("1", "2") else 0
        return PingResult(source=self.device.name, destination=destination, sent=count, received=received)

    async def routes(self, network_instance: str) -> list[Route]:
        FakePlatform.table_reads.append((self.device.name, "routes"))
        if self.device.name == "broken":
            raise PlatformError("broken: connection refused")
        hosts = {"leaf1": "198.51.100.8/30", "leaf2": "198.51.100.12/30"}[self.device.name]
        table = [
            (hosts, "local", NextHop(interface="ethernet-1/1.0")),
            ("10.0.0.0/31", "local", NextHop(interface="ethernet-1/49.0")),
            ("0.0.0.0/0", "static", NextHop(address="10.0.0.1")),
        ]
        return [
            Route(device=self.device.name, network_instance=network_instance, prefix=prefix, protocol=protocol, next_hops=[hop])
            for prefix, protocol, hop in table
        ]


def calls(name: str, arguments: dict[str, Any], call_id: str = "call_1", content: str = "") -> dict[str, Any]:
    """A model reply that calls one tool."""
    tool_calls = [{"id": call_id, "function": {"name": name, "arguments": arguments}}]
    return {"role": "assistant", "content": content, "tool_calls": tool_calls}


def says(text: str) -> dict[str, Any]:
    """A model reply that answers."""
    return {"role": "assistant", "content": text}


class CabledPlatform(FakePlatform):
    """
    The fake platform with leaf1's ethernet-1/1 cabled to leaf2's. Each read, each
    port counts 10,000 more packets sent. leaf2 counts 9,898 arriving and 2 more with
    errors, which in_packets leaves out (as NX-OS's does), so 100 of leaf1's never
    arrive; leaf1 counts all 10,000 of leaf2's.
    """

    async def lldp_neighbors(self) -> list[LldpNeighbor]:
        if self.device.name not in ("leaf1", "leaf2"):
            return await super().lldp_neighbors()
        other = "leaf2" if self.device.name == "leaf1" else "leaf1"
        return [LldpNeighbor(device=self.device.name, interface="ethernet-1/1", neighbor=other, neighbor_interface="ethernet-1/1")]

    async def interface_counters(self) -> list[InterfaceCounters]:
        [port] = await super().interface_counters()
        reads = FakePlatform.counter_reads[self.device.name]
        arrived, errors = (9_898, 2) if self.device.name == "leaf2" else (10_000, 0)
        return [port.model_copy(update={"out_packets": reads * 10_000, "in_packets": reads * arrived, "in_errors": reads * errors})]


class ChangingPlatform(FakePlatform):
    """
    The fake platform, where leaf1 hears OSPF neighbor 10.0.0.2 (full) on ethernet-1/49.0
    until a test sets changed. Then the neighbor is gone, and leaf1's default route goes
    via 10.0.0.5 instead of 10.0.0.1. The other devices run no OSPF.
    """

    changed = False

    async def ospf_neighbors(self) -> list[OspfNeighbor]:
        if self.device.name == "broken":
            raise PlatformError("broken: connection refused")
        if self.device.name != "leaf1" or ChangingPlatform.changed:
            return []
        return [OspfNeighbor(
            device="leaf1", network_instance="default", area="0.0.0.0", interface="ethernet-1/49.0", router_id="10.0.0.2",
            state="full", uptime_seconds=int(time.time()) % 1000,
        )]

    async def routes(self, network_instance: str) -> list[Route]:
        found = await super().routes(network_instance)
        if self.device.name != "leaf1" or not ChangingPlatform.changed:
            return found
        moved = [NextHop(address="10.0.0.5")]
        return [route.model_copy(update={"next_hops": moved}) if route.prefix == "0.0.0.0/0" else route for route in found]


class QueuedPlatform(FakePlatform):
    """
    The fake platform with output queues, which counts each queue drop as an output
    error too, as SR Linux does. Each read, ethernet-1/1's best-effort queue sends 997
    more packets and drops 3, and its control queue sends 10; the rest carry nothing.
    """

    queue_drops_counted_in = "out_errors"

    async def interface_counters(self) -> list[InterfaceCounters]:
        [port] = await super().interface_counters()
        return [port.model_copy(update={"out_errors": FakePlatform.counter_reads[self.device.name] * 3})]

    async def queue_counters(self) -> list[QueueCounters]:
        reads = FakePlatform.counter_reads[self.device.name]

        def queue(name: str, sent: int, dropped: int = 0) -> QueueCounters:
            return QueueCounters(
                device=self.device.name, interface="ethernet-1/1", queue=name, forwarding_classes=[f"fc{name[-1]}"],
                transmitted_packets=sent, transmitted_octets=sent * 1000, dropped_packets=dropped,
                dropped_octets=dropped * 1000,
            )

        return [queue("unicast-0", reads * 997, reads * 3), queue("unicast-6", reads * 10), queue("multicast-0", 0)]


class ScriptedOllama:
    """
    Streams the scripted replies to /api/chat in order, and keeps every request.
    A reply given as a list is streamed as those chunks. With gated=True, each
    reply waits for gate to be set, so a test can hold an answer in flight.
    """

    def __init__(self, *replies: dict[str, Any] | list[dict[str, Any]], gated: bool = False) -> None:
        self.replies = list(replies)
        self.requests: list[dict[str, Any]] = []
        self.entered = asyncio.Event()
        self.gate = asyncio.Event()
        if not gated:
            self.gate.set()

    async def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(json.loads(request.content))
        self.entered.set()
        await self.gate.wait()
        if not self.replies:
            return httpx.Response(404, json={"error": "model 'missing' not found"})
        reply = self.replies.pop(0)
        chunks = reply if isinstance(reply, list) else [reply]
        lines = [json.dumps({"message": chunk, "done": False}) for chunk in chunks]
        lines.append(json.dumps({"message": {"role": "assistant", "content": ""}, "done": True}))
        return httpx.Response(200, text="\n".join(lines) + "\n", headers={"Content-Type": "application/x-ndjson"})

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(base_url="http://ollama.test", transport=httpx.MockTransport(self.handler))

    def messages(self, request: int) -> list[dict[str, Any]]:
        return self.requests[request]["messages"]


@functools.cache
def signing_key(number: int) -> rsa.RSAPrivateKey:
    """The issuer's numbered RSA key, made once for the whole run: making one takes a while."""
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


class FakeIssuer:
    """
    An OpenID Connect issuer, as Keycloak answers for a realm, through a transport:
    its discovery document, its signing keys (with an encryption key beside them, as
    Keycloak's), and a token endpoint where a program trades its client ID and secret
    for an access token. It signs with its newest key, and rotate makes a new one.
    fetches counts the requests for each path.

    A person signs in as a browser would: authorize takes the address a client sent
    them to and gives the one the issuer sends them back to, with a code, which the
    client trades at the token endpoint (with its secret and PKCE verifier) for an
    access token, a refresh token, and an ID token. sign_out ends every person's
    sessions, so their refresh tokens are refused.
    """

    def __init__(self, url: str = "http://keycloak.test/realms/netgpt", audience: str = "http://127.0.0.1:8081") -> None:
        self.url = url
        self.audience = audience
        # What the discovery document calls the issuer: its own URL, unless a test says otherwise.
        self.calls_itself = url
        self.lifetime = 300
        self.clients = {"netgpt-chat": "s3cret-for-tests"}
        # How long a person's refresh token lasts, as Keycloak's refresh_expires_in.
        self.session_lifetime = 1800
        self.codes: dict[str, dict[str, str]] = {}
        self.refresh_tokens: dict[str, dict[str, str]] = {}
        self.kids: list[str] = []
        # An issuer that can't be reached: every request fails to connect.
        self.down = False
        # Each person's and program's role, where it isn't the operator's.
        self.roles: dict[str, str] = {}
        self.fetches: Counter[str] = Counter()
        self.serial = itertools.count(1)
        self.transport = httpx.MockTransport(self.handle)
        self.rotate()

    def rotate(self) -> str:
        """Sign with a new key from now on, publishing it beside the old ones."""
        self.kids.append(f"key-{len(self.kids) + 1}")
        return self.kids[-1]

    def mint(self, kid: str | None = None, **claims: Any) -> str:
        """An access token for a person, for the engine, signed with the newest key; a claim given as None is left out."""
        now = int(time.time())
        found = {
            "iss": self.url,
            "aud": [self.audience, "account"],
            "exp": now + self.lifetime,
            "iat": now,
            "jti": f"token-{next(self.serial)}",
            "typ": "Bearer",
            "azp": "netgpt-page",
            "sub": "0f6c0d6e-person",
            "preferred_username": "ada",
        }
        found.update(claims)
        if "realm_access" not in claims:
            # Keycloak's realm roles: the person's, and the one every person in a realm has.
            person = str(found["preferred_username"])
            found["realm_access"] = {"roles": [self.roles.get(person, OPERATOR), "default-roles-netgpt"]}
        signer = kid or self.kids[-1]
        number = self.kids.index(signer) + 1 if signer in self.kids else 99
        payload = {name: value for name, value in found.items() if value is not None}
        return jwt.encode(payload, signing_key(number), algorithm="RS256", headers={"kid": signer})

    def program_token(self, client_id: str) -> str:
        """An access token for a program that logged in with its own secret, as Keycloak makes one."""
        return self.mint(
            azp=client_id,
            client_id=client_id,
            preferred_username=f"service-account-{client_id}",
            sub=f"0f6c0d6e-{client_id}",
            realm_access={"roles": [self.roles.get(client_id, OPERATOR)]},
        )

    def authorize(self, address: str, username: str = "ada") -> str:
        """Sign username in at the address a client sent the browser to; the address the browser is sent back to."""
        asked = dict(parse_qsl(urlsplit(address).query))
        assert address.startswith(f"{self.url}/protocol/openid-connect/auth?")
        assert asked["response_type"] == "code" and asked["client_id"] in self.clients and "openid" in asked["scope"].split()
        assert asked["code_challenge_method"] == "S256"
        code = f"code-{next(self.serial)}"
        self.codes[code] = {**asked, "username": username}
        return f"{asked['redirect_uri']}?{urlencode({'state': asked['state'], 'code': code, 'iss': self.url})}"

    def sign_out(self) -> None:
        """End every person's session here, as Keycloak's sign-out does."""
        self.refresh_tokens.clear()

    def person_tokens(self, client_id: str, username: str, nonce: str | None) -> dict[str, Any]:
        """What the token endpoint answers a person's sign-in, or its renewal, with."""
        refresh = f"refresh-{next(self.serial)}"
        self.refresh_tokens[refresh] = {"client_id": client_id, "username": username}
        id_claims = {"typ": "ID", "aud": client_id, "azp": client_id, "preferred_username": username, "nonce": nonce}
        # Keycloak writes the realm roles into the access token, not the ID token.
        id_claims["realm_access"] = None
        realm = {"roles": [self.roles.get(username, OPERATOR), "default-roles-netgpt"]}
        return {
            "access_token": self.mint(azp=client_id, preferred_username=username, realm_access=realm),
            "expires_in": self.lifetime,
            "refresh_token": refresh,
            "refresh_expires_in": self.session_lifetime,
            "id_token": self.mint(**id_claims),
            "token_type": "Bearer",
        }

    def published(self) -> list[dict[str, Any]]:
        keys = []
        for number, kid in enumerate(self.kids, start=1):
            key = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(signing_key(number).public_key()))
            keys.append({**key, "kid": kid, "use": "sig", "alg": "RS256"})
        encryption = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(signing_key(100).public_key()))
        return [*keys, {**encryption, "kid": "encryption", "use": "enc", "alg": "RSA-OAEP"}]

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if self.down:
            raise httpx.ConnectError("All connection attempts failed", request=request)
        self.fetches[path] += 1
        base = httpx.URL(self.url).path
        if path == f"{base}/.well-known/openid-configuration":
            return httpx.Response(
                200,
                json={
                    "issuer": self.calls_itself,
                    "jwks_uri": f"{self.url}/protocol/openid-connect/certs",
                    "authorization_endpoint": f"{self.url}/protocol/openid-connect/auth",
                    "token_endpoint": f"{self.url}/protocol/openid-connect/token",
                    "end_session_endpoint": f"{self.url}/protocol/openid-connect/logout",
                },
            )
        if path == f"{base}/protocol/openid-connect/certs":
            return httpx.Response(200, json={"keys": self.published()})
        if path == f"{base}/protocol/openid-connect/token" and request.method == "POST":
            scheme, _, encoded = request.headers.get("authorization", "").partition(" ")
            client_id, _, secret = base64.b64decode(encoded).decode().partition(":") if scheme == "Basic" else ("", "", "")
            if self.clients.get(client_id) != secret or not secret:
                refused = {"error": "unauthorized_client", "error_description": "Invalid client or Invalid client credentials"}
                return httpx.Response(401, json=refused)
            form = dict(parse_qsl(request.content.decode()))
            if form.get("grant_type") == "authorization_code":
                asked = self.codes.pop(form.get("code", ""), None)
                if asked is None or asked["client_id"] != client_id or asked["redirect_uri"] != form.get("redirect_uri"):
                    return httpx.Response(400, json={"error": "invalid_grant", "error_description": "Code not valid"})
                verifier = form.get("code_verifier", "").encode()
                challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier).digest()).rstrip(b"=").decode()
                if challenge != asked["code_challenge"]:
                    return httpx.Response(400, json={"error": "invalid_grant", "error_description": "PKCE verification failed"})
                return httpx.Response(200, json=self.person_tokens(client_id, asked["username"], asked.get("nonce")))
            if form.get("grant_type") == "refresh_token":
                held = self.refresh_tokens.get(form.get("refresh_token", ""))
                if held is None or held["client_id"] != client_id:
                    return httpx.Response(400, json={"error": "invalid_grant", "error_description": "Session not active"})
                return httpx.Response(200, json=self.person_tokens(client_id, held["username"], None))
            if form.get("grant_type") != "client_credentials":
                return httpx.Response(400, json={"error": "unsupported_grant_type"})
            return httpx.Response(
                200, json={"access_token": self.program_token(client_id), "expires_in": self.lifetime, "token_type": "Bearer"}
            )
        return httpx.Response(404, json={"error": "not found"})
