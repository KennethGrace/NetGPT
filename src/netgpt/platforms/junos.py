"""
The Junos platform module talks to Juniper Junos over NETCONF, carried by SSH.

Every Junos operational command has an RPC that returns XML (`show ... | display
xml rpc` names it), so most queries need no screen scraping. CLI commands go
through the `<command>` RPC after the read-only check. The session speaks NETCONF
1.0, whose messages end with `]]>]]>`, and opens at the first RPC.
"""

from __future__ import annotations

import asyncio
import ipaddress
import re
import xml.etree.ElementTree as ElementTree
from datetime import UTC, datetime
from typing import Protocol
from xml.sax.saxutils import escape

import asyncssh

from netgpt.guard import JUNIPER_JUNOS
from netgpt.inventory import Credentials, Device
from netgpt.platforms.base import Platform, PlatformError, aggregated, lldp_off
from netgpt.platforms.ssh import TIMEOUT, SshLogin
from netgpt.primitives import (
    ArpEntry,
    BgpSession,
    CommandOutput,
    Interface,
    InterfaceCounters,
    LldpNeighbor,
    MacEntry,
    NextHop,
    OspfInterface,
    OspfNeighbor,
    Route,
    SystemInfo,
)

END_OF_MESSAGE = "]]>]]>"
HELLO = (
    '<hello xmlns="urn:ietf:params:xml:ns:netconf:base:1.0"><capabilities>'
    "<capability>urn:ietf:params:netconf:base:1.0</capability></capabilities></hello>"
)

NETWORK_INSTANCE_NAME = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
# Junos calls the main routing instance master; NetGPT calls it default on every platform, and accepts either.
MAIN_INSTANCE = {"default", "master"}
# Routing instances Junos keeps for itself, and interfaces it uses internally (to its packet engines,
# services, and label switching). Neither is part of the network anyone configured.
PRIVATE_INSTANCE = re.compile(r"^__.*__$")
INTERNAL_INTERFACES = re.compile(r"^(bme|cbp|dsc|esi|fti|gre|ipip|jsrv|lsi|mtun|pfe-|pfh-|pimd|pime|pip|pp\d|rbeb|tap|vtep)")
# The ports whose counters are polled: Ethernet ports and aggregates.
PORTS = re.compile(r"^((ge|xe|et|mge)-\d+/\d+/\d+|ae\d+)$")
SPEED = re.compile(r"^(\d+(?:\.\d+)?)\s*([kmgt])bps$", re.IGNORECASE)
SPEED_UNITS = {"k": 10**3, "m": 10**6, "g": 10**9, "t": 10**12}
PORT_SUFFIX = re.compile(r"\+\d+$")
# The logical unit Junos gives a port nobody configured.
UNCONFIGURED_UNIT = ".16386"

# What Junos's next-hop types do with a packet; any other type forwards it.
NEXT_HOP_ACTIONS = {"local": "receive", "receive": "receive", "multirecv": "receive", "reject": "drop", "discard": "drop"}

# OSPF in NetGPT's words, from Junos's: an interface's state and network type, an area's type, and a neighbor's state.
OSPF_STATES = {"pttopt": "point-to-point", "dr": "designated-router", "bdr": "backup-designated-router",
               "drother": "dr-other", "waiting": "waiting", "down": "down", "loopback": "loopback"}
NETWORK_TYPES = {"p2p": "point-to-point", "lan": "broadcast", "nbma": "non-broadcast", "p2mp": "point-to-multipoint"}
AREA_TYPES = {"not stub": "normal", "stub": "stub", "stub nssa": "nssa"}
NEIGHBOR_STATES = {"2way": "2-way"}
# The kinds of routing instance OSPF can run in besides the main one, and Junos's management instance, which runs none.
ROUTING_INSTANCES = {"vrf", "virtual-router"}
MANAGEMENT_INSTANCE = "mgmt_junos"
NO_ROUTER = "0.0.0.0"

# How Junos Evolved fails a query whose daemon it hasn't started, since nothing configured needs it.
NOT_RUNNING = "the {subsystem} subsystem is not running"

# Added to the error when Junos can't parse a command. Models reach for Cisco's commands; working examples
# and the typed tools stop the guessing.
CLI_HINT = (
    "This device runs Juniper Junos, whose commands differ from Cisco's. For example: show interfaces terse, "
    "show route table inet.0, show route table inet6.0, show route table <instance>.inet.0, show bgp summary, "
    "show bgp neighbor, show isis adjacency, show ospf neighbor instance all, show ethernet-switching table, "
    "show ospf interface detail, show configuration protocols ospf, show arp no-resolve, show lldp neighbors. "
    "The typed tools (interfaces, arp_table, mac_table, routes, bgp_sessions, lldp_neighbors, ospf_interfaces, "
    "ospf_neighbors) return the same records from every platform."
)


class Session(Protocol):
    """A NETCONF session: send one RPC's body, get back the reply's XML."""

    async def open(self) -> None: ...

    async def rpc(self, body: str) -> str: ...

    async def close(self) -> None: ...


class NetconfOverSsh:
    """A NETCONF 1.0 session over SSH, opened at the first RPC, one RPC at a time."""

    def __init__(self, device: Device, credentials: Credentials) -> None:
        self._device = device
        self._login = SshLogin(device, credentials)
        self._writer: asyncssh.SSHWriter[str] | None = None
        self._reader: asyncssh.SSHReader[str] | None = None
        self._lock = asyncio.Lock()
        self._message_id = 0

    async def _open(self) -> None:
        connection = await self._login.connection()
        try:
            self._writer, self._reader, _ = await connection.open_session(subsystem="netconf", encoding="utf-8")
            self._writer.write(HELLO + END_OF_MESSAGE)
            await asyncio.wait_for(self._reader.readuntil(END_OF_MESSAGE), TIMEOUT)
        except TimeoutError:
            # Before OSError, which it is a kind of. Python's TimeoutError has no message of its own.
            await self.close()
            said = f"logged in, but NETCONF sent no hello within {TIMEOUT:g} seconds."
            raise PlatformError(f"{self._device.name}: {said}") from None
        except (OSError, asyncssh.Error, asyncio.IncompleteReadError) as error:
            await self.close()
            raise PlatformError(f"{self._device.name}: {type(error).__name__}: {error}") from error

    async def open(self) -> None:
        """Log in and exchange hellos now, if the session isn't open, rather than at the next RPC."""
        async with self._lock:
            if self._writer is None:
                await self._open()

    async def rpc(self, body: str) -> str:
        async with self._lock:
            if self._writer is None:
                await self._open()
            assert self._writer is not None and self._reader is not None
            self._message_id += 1
            try:
                self._writer.write(f'<rpc message-id="{self._message_id}">{body}</rpc>{END_OF_MESSAGE}')
                reply = await asyncio.wait_for(self._reader.readuntil(END_OF_MESSAGE), TIMEOUT)
            except TimeoutError:
                # A reply that never came, or came partway, leaves the session out of step, so the next RPC starts a new one.
                await self.close()
                raise PlatformError(f"{self._device.name}: no NETCONF reply within {TIMEOUT:g} seconds.") from None
            except (OSError, asyncssh.Error, asyncio.IncompleteReadError) as error:
                await self.close()
                raise PlatformError(f"{self._device.name}: {type(error).__name__}: {error}") from error
            return reply[: -len(END_OF_MESSAGE)]

    async def close(self) -> None:
        self._writer, self._reader = None, None
        await self._login.close()


def text_of(element: ElementTree.Element | None, path: str) -> str | None:
    """The stripped text at a path below an element, or None when it is absent or empty."""
    found = element.find(path) if element is not None else None
    text = (found.text or "").strip() if found is not None else ""
    return text or None


def seconds_of(element: ElementTree.Element | None, path: str) -> int | None:
    """
    The junos:seconds attribute at a path, which Junos gives a time beside its text: seconds since 1970 for a
    date-time, or a length for a time-length. The attribute keeps its namespace, which tags lose.
    """
    found = element.find(path) if element is not None else None
    for key, value in (found.attrib.items() if found is not None else ()):
        if key.rsplit("}", 1)[-1] == "seconds" and value.strip().isdigit():
            return int(value)
    return None


def int_of(element: ElementTree.Element | None, path: str) -> int | None:
    text = text_of(element, path)
    return int(text) if text is not None and text.isdigit() else None


def in_use(physical: ElementTree.Element) -> bool:
    """
    Whether a port's counters are worth keeping: it is up, or someone configured it.
    Junos lists every port of the chassis, and one nobody configured has only a
    placeholder unit (SR Linux lists only the ports configured). A configured port
    that is down is kept, so its going down is seen.
    """
    if text_of(physical, "oper-status") == "up" or text_of(physical, "admin-status") == "down":
        return True
    units = [text_of(logical, "name") or "" for logical in physical.findall("logical-interface")]
    return any(not unit.endswith(UNCONFIGURED_UNIT) for unit in units)


def instance_name(name: str | None) -> str:
    """The network instance, named as NetGPT names it on every platform."""
    return "default" if name in (None, "master") else name


def filter_output(output: str, pipe: str) -> str:
    """
    Apply one Junos output filter, as the CLI would. Junos's <command> RPC ignores
    pipes without saying so, so the driver filters what comes back itself.
    """
    verb, _, argument = pipe.strip().partition(" ")
    argument = argument.strip().strip('"').strip("'")
    lines = output.splitlines()
    if verb in ("match", "except", "find"):
        try:
            pattern = re.compile(argument, re.IGNORECASE)
        except re.error:
            pattern = re.compile(re.escape(argument), re.IGNORECASE)
        if verb == "find":
            start = next((index for index, line in enumerate(lines) if pattern.search(line)), len(lines))
            return "\n".join(lines[start:])
        return "\n".join(line for line in lines if bool(pattern.search(line)) == (verb == "match"))
    if verb == "count":
        return f"Count: {len([line for line in lines if line.strip()])} lines"
    if verb == "last":
        return "\n".join(lines[-int(argument) :] if argument.isdigit() and int(argument) > 0 else lines)
    if verb == "trim":
        return "\n".join(line[int(argument) :] for line in lines) if argument.isdigit() else output
    return output  # no-more: there is no pager here to turn off.


def with_prefix(address: str | None) -> str | None:
    """
    An interface address with its prefix length. Junos leaves the length off a
    loopback's address, which is a single host. Link-local addresses come back
    as None: every IPv6 interface has one, and they name no network.
    """
    try:
        interface = ipaddress.ip_interface(address or "")
    except ValueError:
        return None
    return None if interface.is_link_local else str(interface)


def port_speed(value: str | None) -> int | None:
    """Read a port speed such as 10Gbps or 1000mbps as bits per second."""
    match = SPEED.match(value or "")
    return int(float(match.group(1)) * SPEED_UNITS[match.group(2).lower()]) if match else None


def remote_port(neighbor: ElementTree.Element) -> str | None:
    """
    The neighbor's port. Junos and most switches send the port's name; a host often
    sends its MAC address instead, and names the port in the description.
    """
    port = text_of(neighbor, "lldp-remote-port-id")
    if (text_of(neighbor, "lldp-remote-port-id-subtype") or "").lower().startswith("mac"):
        return text_of(neighbor, "lldp-remote-port-description") or port
    return port


def arrival_tables(peer: ElementTree.Element) -> list[ElementTree.Element]:
    """
    The tables a session's routes arrive in: the main ones (inet.0), the bgp.* ones
    that VPN families arrive in, and the session's own instance's. Junos lists each
    VPN route again in every instance table that imports it (Global.evpn.0), and
    counting those too would count it twice.
    """
    instance = text_of(peer, "peer-cfg-rti") or "master"
    found = []
    for rib in peer.findall("bgp-rib"):
        parts = (text_of(rib, "name") or "").split(".")
        if len(parts) == 2 or parts[0] in ("bgp", instance):
            found.append(rib)
    return found


def router_or_none(value: str | None) -> str | None:
    """Read a router ID, where 0.0.0.0 means none (the DR of a point-to-point link)."""
    return None if value in (None, NO_ROUTER) else value


def with_mask(address: str | None, mask: str | None) -> str | None:
    """An address with the prefix length of its dotted mask: 10.254.0.0 and 255.255.255.254 are 10.254.0.0/31."""
    if address is None:
        return None
    try:
        return str(ipaddress.ip_interface(f"{address}/{mask}")) if mask else address
    except ValueError:
        return address


def ospf_interface(device: str, instance: str, router_id: str | None, interface: ElementTree.Element) -> OspfInterface:
    """Read one interface of Junos's OSPF interface detail."""
    state = (text_of(interface, "ospf-interface-state") or "").lower()
    stub = (text_of(interface, "ospf-stub-type") or "").lower()
    return OspfInterface(
        device=device,
        network_instance=instance_name(instance),
        router_id=router_id,
        area=text_of(interface, "ospf-area") or "",
        interface=text_of(interface, "interface-name") or "",
        address=with_mask(text_of(interface, "interface-address"), text_of(interface, "address-mask")),
        network_type=NETWORK_TYPES.get((text_of(interface, "interface-type") or "").lower()),
        state=OSPF_STATES.get(state, state or None),
        area_type=AREA_TYPES.get(stub, stub or None),
        passive=interface.find("passive") is not None,
        # A keychain's authentication is "Cryptographic", with the algorithm beside it; a key of its own is MD5.
        authentication=(
            text_of(interface, "authentication-key-algorithm") or text_of(interface, "authentication-type") or ""
        ).lower() or None,
        keychain=text_of(interface, "authentication-key-chain"),
        cost=int_of(interface, "interface-cost"),
        hello_interval=int_of(interface, "hello-interval"),
        dead_interval=int_of(interface, "dead-interval"),
        mtu=int_of(interface, "mtu"),
        neighbors=int_of(interface, "neighbor-count"),
        designated_router=router_or_none(text_of(interface, "dr-id")),
        backup_designated_router=router_or_none(text_of(interface, "bdr-id")),
    )


def next_hops(entry: ElementTree.Element, protocol: str) -> list[NextHop]:
    """
    Read one route's next hops. A route for the device's own address, or one that
    receives or rejects, says so in its next-hop type. Where Junos selected some of
    several next hops, only those forward.
    """
    action = NEXT_HOP_ACTIONS.get((text_of(entry, "nh-type") or "").lower())
    if action is not None:
        return [NextHop(action=action)]
    hops = entry.findall("nh")
    selected = [hop for hop in hops if hop.find("selected-next-hop") is not None]
    return [
        NextHop(
            address=None if protocol in ("direct", "local") else text_of(hop, "to"),
            interface=text_of(hop, "via") or text_of(hop, "nh-local-interface"),
        )
        for hop in selected or hops
    ]


class JunosPlatform(Platform):
    policy = JUNIPER_JUNOS
    management_interfaces = re.compile(r"^(em|fxp|me)\d+$|^vme$")

    def __init__(self, device: Device, credentials: Credentials, session: Session | None = None) -> None:
        """The session is only for tests, which replay recorded replies through it."""
        super().__init__(device, credentials)
        self._session = session or NetconfOverSsh(device, credentials)

    async def open(self) -> None:
        await self._session.open()

    async def close(self) -> None:
        await self._session.close()

    async def _rpc(self, body: str) -> ElementTree.Element:
        """Make one RPC and return the reply with namespaces removed. Errors fail it; warnings don't."""
        text = await self._session.rpc(body)
        try:
            reply = ElementTree.fromstring(text.strip())
        except ElementTree.ParseError as error:
            raise PlatformError(f"{self.device.name}: an unreadable NETCONF reply: {error}") from error
        for element in reply.iter():
            element.tag = element.tag.rsplit("}", 1)[-1]
        failures = [error for error in reply.iter("rpc-error") if text_of(error, "error-severity") != "warning"]
        if failures:
            messages = []
            for failure in failures:
                message = text_of(failure, "error-message") or "an error with no message"
                bad = text_of(failure, "error-info/bad-element")
                messages.append(f"{message}: {bad}" if bad else message)
            raise PlatformError(f"{self.device.name}: {'; '.join(messages)}")
        return reply

    async def show(self, command: str, max_chars: int = 50_000) -> CommandOutput:
        try:
            return await super().show(command, max_chars)
        except PlatformError as error:
            if "syntax error" in str(error):
                raise PlatformError(f"{error.args[0].rstrip()}. {CLI_HINT}") from error
            raise

    async def _run_checked_cli(self, command: str) -> str:
        head, *pipes = command.split("|")
        displays = [pipe.split()[1:] for pipe in pipes if pipe.split()[0] == "display"]
        if any(display not in (["xml"], ["json"]) for display in displays):
            raise PlatformError(f"{self.device.name}: of the display options, only | display xml and | display json work here.")
        output_format = displays[-1][0] if displays else "text"
        reply = await self._rpc(f'<command format="{output_format}">{escape(head.strip())}</command>')
        if output_format == "xml":
            output = "".join(ElementTree.tostring(child, encoding="unicode") for child in reply)
        else:
            found = reply.find(".//output")
            output = found.text or "" if found is not None else "".join(reply.itertext())
        if not output.strip() and not len(reply):
            # Junos answers some commands it doesn't have (show ip route) with nothing at all, not an error.
            raise PlatformError(f"{self.device.name}: the device returned nothing for '{head.strip()}'. {CLI_HINT}")
        for pipe in pipes:
            if pipe.split()[0] != "display":
                output = filter_output(output, pipe)
        return output

    async def system(self) -> list[SystemInfo]:
        # In a reply with a routing engine per member (a virtual chassis, or two engines), the first is the one asked.
        software = (await self._rpc("<get-software-information/>")).find(".//software-information")
        uptime = await self._rpc("<get-system-uptime-information/>")
        chassis = (await self._rpc("<get-chassis-inventory/>")).find(".//chassis")
        version = text_of(software, "junos-version")
        booted, now = seconds_of(uptime, ".//system-booted-time/date-time"), seconds_of(uptime, ".//current-time/date-time")
        evolved = software is not None and software.find("yocto-version") is not None or "EVO" in (version or "")
        product = text_of(software, "product-model")
        return [
            SystemInfo(
                device=self.device.name,
                hostname=text_of(software, "host-name"),
                model=text_of(chassis, "description") or (product.upper() if product else None),
                os="Junos Evolved" if evolved else "Junos",
                version=version,
                serial=text_of(chassis, "serial-number"),
                booted=datetime.fromtimestamp(booted, UTC) if booted is not None else None,
                uptime_seconds=now - booted if booted is not None and now is not None else None,
            )
        ]

    async def lldp_neighbors(self) -> list[LldpNeighbor]:
        # The summary names each neighbor's system but not its port, which only each port's detail gives.
        try:
            summary = await self._rpc("<get-lldp-neighbors-information/>")
        except PlatformError as error:
            # Junos Evolved runs LLDP's daemon only where LLDP is configured, and says so in its own words.
            if NOT_RUNNING.format(subsystem="l2cpd-service") in str(error):
                raise lldp_off(self.device.name, "Junos says its l2cpd-service subsystem is not running") from error
            raise
        ports = dict.fromkeys(
            port
            for neighbor in summary.iter("lldp-neighbor-information")
            if (port := text_of(neighbor, "lldp-local-port-id") or text_of(neighbor, "lldp-local-interface"))
        )
        found = []
        for port in ports:
            detail = await self._rpc(
                f"<get-lldp-interface-neighbors><interface-device>{escape(port)}</interface-device></get-lldp-interface-neighbors>"
            )
            found += [
                LldpNeighbor(
                    device=self.device.name,
                    interface=text_of(neighbor, "lldp-local-interface") or port,
                    neighbor=text_of(neighbor, "lldp-remote-system-name"),
                    neighbor_interface=remote_port(neighbor),
                    neighbor_chassis_id=text_of(neighbor, "lldp-remote-chassis-id"),
                )
                for neighbor in detail.iter("lldp-neighbor-information")
            ]
        return found

    async def _instances(self) -> dict[str, str]:
        """
        Which routing instance each interface is in. The main instance lists no
        interfaces: an interface no other instance lists is in it.
        """
        instances = await self._rpc("<get-instance-information><detail/></get-instance-information>")
        return {
            interface: text_of(instance, "instance-name") or ""
            for instance in instances.iter("instance-core")
            for member in instance.iter("instance-interface")
            if (interface := text_of(member, "interface-name"))
        }

    @staticmethod
    def _internal(interface: str, instance: str | None) -> bool:
        """Whether an interface is one Junos uses for itself, or a placeholder for a port nobody configured."""
        return bool(
            INTERNAL_INTERFACES.match(interface)
            or PRIVATE_INSTANCE.match(instance or "")
            or interface.endswith(UNCONFIGURED_UNIT)
        )

    async def interfaces(self) -> list[Interface]:
        terse = await self._rpc("<get-interface-information><terse/></get-interface-information>")
        instance_of = await self._instances()
        found = []
        members: list[tuple[str, str, str | None]] = []
        for logical in terse.iter("logical-interface"):
            name = text_of(logical, "name")
            instance = instance_of.get(name or "")
            if not name or self._internal(name, instance):
                continue
            families = {text_of(family, "address-family-name"): family for family in logical.findall("address-family")}
            if (bundle := text_of(families.get("aenet"), "ae-bundle-name")) is not None:
                # A port in an aggregate (its aenet unit): its traffic and MAC table entries are the aggregate's.
                members.append((name, bundle.split(".")[0], text_of(logical, "oper-status")))
                continue
            bridged = bool({"eth-switch", "ethernet-switching", "bridge"} & set(families))
            addresses = [
                address
                for family in ("inet", "inet6")
                for entry in (families[family].findall("interface-address") if family in families else [])
                if (address := with_prefix(text_of(entry, "ifa-local")))
            ]
            found.append(
                Interface(
                    device=self.device.name,
                    name=name,
                    network_instance=(instance or "default-switch") if bridged else instance_name(instance),
                    mode="bridged" if bridged else "routed",
                    addresses=addresses,
                    oper_state=text_of(logical, "oper-status"),
                )
            )
        return found + aggregated(self.device.name, found, members)

    async def interface_counters(self) -> list[InterfaceCounters]:
        # Every port in one request, so the ports are read together: a poll stamps them all with one moment.
        # Asked one port at a time, a vJunos-switch's 13 took 5 to 11 seconds, and its cables read as losing
        # packets they hadn't. Only the extensive level counts link flaps on Junos Evolved (statistics with detail
        # has the errors and drops, but not those): 600 KB for a vJunos-switch's 85 interfaces, in 2 to 3 seconds.
        reply = await self._rpc("<get-interface-information><extensive/></get-interface-information>")
        found = []
        for physical in reply.iter("physical-interface"):
            port = text_of(physical, "name") or ""
            traffic = physical.find("traffic-statistics")
            if not PORTS.match(port) or traffic is None or not in_use(physical):
                continue

            def count(path: str, within: ElementTree.Element | None = physical) -> int:
                return int_of(within, path) or 0

            found.append(
                InterfaceCounters(
                    device=self.device.name,
                    interface=port,
                    oper_state=text_of(physical, "oper-status"),
                    speed_bps=port_speed(text_of(physical, "speed")),
                    in_octets=count("input-bytes", traffic),
                    out_octets=count("output-bytes", traffic),
                    in_packets=count("input-packets", traffic),
                    out_packets=count("output-packets", traffic),
                    in_errors=count("input-error-list/input-errors"),
                    out_errors=count("output-error-list/output-errors"),
                    in_discards=count("input-error-list/input-drops"),
                    out_discards=count("output-error-list/output-drops"),
                    carrier_transitions=int_of(physical, "output-error-list/carrier-transitions"),
                )
            )
        return found

    async def mac_table(self) -> list[MacEntry]:
        try:
            reply = await self._rpc("<get-ethernet-switching-table-information/>")
        except PlatformError as error:
            # Junos Evolved runs MAC learning only where something bridges. A router that bridges nothing has no MAC
            # entries, as every other platform's routers answer.
            if NOT_RUNNING.format(subsystem="l2-learning") in str(error):
                return []
            raise
        found = []
        for vlan in reply.iter("l2ng-l2ald-mac-entry-vlan"):
            instance = text_of(vlan, "l2ng-l2-mac-routing-instance") or "default-switch"
            for entry in vlan.iter("l2ng-mac-entry"):
                flags = set((text_of(entry, "l2ng-l2-mac-flags") or "").replace(" ", "").split(","))
                kind = "static" if flags & {"S", "P"} else "remote" if "R" in flags else "dynamic"
                found.append(
                    MacEntry(
                        device=self.device.name,
                        network_instance=instance,
                        mac=text_of(entry, "l2ng-l2-mac-address") or "",
                        interface=text_of(entry, "l2ng-l2-mac-logical-interface") or "",
                        entry_type=kind,
                    )
                )
        return found

    async def arp_table(self) -> list[ArpEntry]:
        reply = await self._rpc("<get-arp-table-information><no-resolve/></get-arp-table-information>")
        instance_of = await self._instances()
        found = []
        for entry in reply.iter("arp-table-entry"):
            # An IRB's entry names the port behind it too: "irb.10 [ge-0/0/22.0]".
            interface = (text_of(entry, "interface-name") or "").split(" ")[0]
            if self._internal(interface, instance_of.get(interface)):
                continue
            flags = entry.find("arp-table-entry-flags")
            flagged = {flag.tag for flag in flags} if flags is not None else set()
            # A virtual-gateway-address is the device's own, answered for with the gateway MAC it shares with its peers.
            origin = "virtual-gateway" if "virtual-gateway-address" in flagged else "static" if "permanent" in flagged else "dynamic"
            found.append(
                ArpEntry(
                    device=self.device.name,
                    interface=interface,
                    ip_address=text_of(entry, "ip-address") or "",
                    mac=text_of(entry, "mac-address"),
                    origin=origin,
                )
            )
        return found

    async def routes(self, network_instance: str) -> list[Route]:
        if not NETWORK_INSTANCE_NAME.match(network_instance):
            raise PlatformError(f"'{network_instance}' is not a valid network instance name.")
        # Each instance keeps IPv4 and IPv6 in tables of their own. One it lacks comes back empty.
        prefix = "" if network_instance in MAIN_INSTANCE else f"{network_instance}."
        found = []
        for table in (f"{prefix}inet.0", f"{prefix}inet6.0"):
            reply = await self._rpc(f"<get-route-information><table>{escape(table)}</table></get-route-information>")
            for destination in reply.iter("rt"):
                for entry in destination.findall("rt-entry"):
                    protocol = (text_of(entry, "protocol-name") or "unknown").lower()
                    found.append(
                        Route(
                            device=self.device.name,
                            network_instance=network_instance,
                            prefix=text_of(destination, "rt-destination") or "",
                            protocol=protocol,
                            next_hops=next_hops(entry, protocol),
                            active=entry.find("current-active") is not None or text_of(entry, "active-tag") == "*",
                            metric=int_of(entry, "metric"),
                            preference=int_of(entry, "preference"),
                        )
                    )
        return found

    async def bgp_sessions(self) -> list[BgpSession]:
        reply = await self._rpc("<get-bgp-neighbor-information/>")
        found = []
        for peer in reply.iter("bgp-peer"):
            # An established session's addresses carry the TCP port: fd00::1+179.
            local = text_of(peer, "local-address") or text_of(peer, "bgp-option-information/local-address")
            ribs = arrival_tables(peer)
            # Junos says None for no error.
            error = text_of(peer, "last-error")
            found.append(
                BgpSession(
                    device=self.device.name,
                    network_instance=instance_name(text_of(peer, "peer-cfg-rti")),
                    peer_address=PORT_SUFFIX.sub("", text_of(peer, "peer-address") or ""),
                    peer_as=int_of(peer, "peer-as"),
                    peer_router_id=router_or_none(text_of(peer, "peer-id")),
                    local_address=PORT_SUFFIX.sub("", local) if local else None,
                    local_as=int_of(peer, "local-as"),
                    group=text_of(peer, "peer-group"),
                    description=text_of(peer, "description"),
                    state=text_of(peer, "peer-state") or "unknown",
                    last_error=None if error == "None" else error,
                    flags=(text_of(peer, "peer-flags") or "").split(),
                    families=(text_of(peer, "bgp-option-information/address-families") or "").split(),
                    flaps=int_of(peer, "flap-count"),
                    received_prefixes=sum(int_of(rib, "received-prefix-count") or 0 for rib in ribs) if ribs else None,
                    active_prefixes=sum(int_of(rib, "active-prefix-count") or 0 for rib in ribs) if ribs else None,
                    sent_prefixes=sum(int_of(rib, "advertised-prefix-count") or 0 for rib in ribs) if ribs else None,
                )
            )
        return found

    async def _routing_instances(self) -> list[str]:
        """The routing instances OSPF can run in: the main one, and each VRF and virtual router someone configured."""
        reply = await self._rpc("<get-instance-information><detail/></get-instance-information>")
        found = ["master"]
        for instance in reply.iter("instance-core"):
            name = text_of(instance, "instance-name") or ""
            if (
                text_of(instance, "instance-type") in ROUTING_INSTANCES
                and name != MANAGEMENT_INSTANCE
                and not PRIVATE_INSTANCE.match(name)
            ):
                found.append(name)
        return found

    async def ospf_interfaces(self) -> list[OspfInterface]:
        # Junos answers instance all for neighbors, but for interfaces and the overview says "OSPF instance is not
        # running" (Junos 23.2 and Junos Evolved 26.2 alike), so each instance is asked on its own. One that runs no
        # OSPF answers the same, with no interfaces.
        found = []
        for instance in await self._routing_instances():
            within = "" if instance == "master" else f"<instance>{escape(instance)}</instance>"
            reply = await self._rpc(f"<get-ospf-interface-information><detail/>{within}</get-ospf-interface-information>")
            interfaces = list(reply.iter("ospf-interface"))
            if not interfaces:
                continue
            # The router ID is only in the overview.
            overview = await self._rpc(f"<get-ospf-overview-information>{within}</get-ospf-overview-information>")
            router_id = router_or_none(text_of(overview, ".//ospf-router-id"))
            found += [ospf_interface(self.device.name, instance, router_id, interface) for interface in interfaces]
        return found

    async def ospf_neighbors(self) -> list[OspfNeighbor]:
        reply = await self._rpc("<get-ospf-neighbor-information><extensive/><instance>all</instance></get-ospf-neighbor-information>")
        found = []
        # Each instance's neighbors are grouped under its name. A reply without the groups is the main instance's.
        for group in list(reply.iter("ospf-instance-neighbor")) or [reply]:
            instance = text_of(group, "ospf-instance-name")
            if PRIVATE_INSTANCE.match(instance or ""):
                continue
            for neighbor in group.iter("ospf-neighbor"):
                state = (text_of(neighbor, "ospf-neighbor-state") or "unknown").lower()
                found.append(
                    OspfNeighbor(
                        device=self.device.name,
                        network_instance=instance_name(instance),
                        area=text_of(neighbor, "ospf-area") or "",
                        interface=text_of(neighbor, "interface-name") or "",
                        router_id=text_of(neighbor, "neighbor-id") or "",
                        address=text_of(neighbor, "neighbor-address"),
                        state=NEIGHBOR_STATES.get(state, state),
                        priority=int_of(neighbor, "neighbor-priority"),
                        dead_seconds=int_of(neighbor, "activity-timer"),
                        # Junos counts the adjacency's time once it forms; until then the neighbor has only an up time.
                        uptime_seconds=seconds_of(neighbor, "neighbor-adjacency-time"),
                    )
                )
        return found
