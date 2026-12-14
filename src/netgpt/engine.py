"""
The engine module is NetGPT's engine: everything it knows about the network, and
how it finds out. It asks the inventory's devices for their tables, concurrently,
keeping each device's failure beside the others' answers; merges the tables into
one graph at layer 2, at layer 3, or as OSPF sees it; walks forwarding paths
through the routing tables; makes views of the graph; runs read-only commands and
pings within the inventory's limits; and owns the poller whose counters give each
port's traffic, and whose history of the tables says what changed in them: each
table's answer says what changed lately in the rows asked for.

An engine at a moment (Engine.at) answers every table as NetGPT last read it then,
from that history, so the tables, the graphs, the paths, and the views of the
network as it was come from the same code as now's. ARP and MAC tables aren't
kept, so the network then has no hosts.

A device's answer can be shared (SharedReads): kept for a while, and handed to
every request that asks within it. A face that serves frontends redrawing every
poll reads through an engine that shares (Engine.reading); the MCP server's engine
reads live, since a model troubleshooting needs what changed a second ago.

The engine has faces, which only translate: the MCP server (netgpt.server) for
models, and an HTTP API for any frontend. The facts, and the limits on what may be
asked, are all here, so every face gets the same ones. So is who may run a command
(netgpt.roles): a face that knows who is asking says so, and the engine refuses a
command to anyone without the operator role, and logs who ran each one.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import logging
import math
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Sequence
from typing import Any, Literal, TypeVar

import icmplib
from pydantic import BaseModel

from netgpt import filters
from netgpt.events import Events, event_lines, happened
from netgpt.forwarding import ForwardingPath, trace_path
from netgpt.guard import GuardError
from netgpt.history import (
    HISTORY, RECENT_CHANGES, Changes, MomentError, Row, Snapshot, ago, change_lines, clock, duration,
)
from netgpt.history import moment as read_moment
from netgpt.inventory import Inventory, InventoryError
from netgpt.platforms import PLATFORMS, Platform, PlatformError, platform_for
from netgpt.platforms import connect as connect_to
from netgpt.platforms.base import UnsupportedError
from netgpt.primitives import (
    ArpEntry,
    BgpSession,
    Collection,
    CommandOutput,
    DeviceError,
    DeviceInfo,
    DevicesAnswer,
    Interface,
    InterfaceTraffic,
    LldpNeighbor,
    MacEntry,
    OspfInterface,
    OspfInterfaces,
    OspfNeighbor,
    PingResult,
    Route,
    SystemInfo,
    TableAnswer,
)
from netgpt.roles import ASKING, COMMANDS_LOG, OPERATOR, Caller
from netgpt.statistics import Chart, ChartError, Metric, Poller
from netgpt.store import StoreError
from netgpt.topology import (
    Layer, PlaneChoice, Topology, build_l3, build_ospf, build_topology, cables, ospf_mismatches, port_of,
)
from netgpt.views import View, focused, make_view

logger = logging.getLogger("netgpt")

# Errors anticipated from a device query: each becomes that device's error in a collection. Anything else is a bug.
EXPECTED_ERRORS = (InventoryError, GuardError, PlatformError)

MAX_SWEEP_ADDRESSES = 1024
# How much of a command's output show returns, unless a face asks for less.
MAX_SHOW_CHARACTERS = 50_000
# From a device, each ping is a command on the device: a /24 takes the better part of a minute.
MAX_DEVICE_SWEEP_ADDRESSES = 256

# The tables a platform reads, by the name of the method that reads each.
Table = Literal[
    "lldp_neighbors", "interfaces", "mac_table", "arp_table", "routes", "bgp_sessions", "ospf_neighbors", "ospf_interfaces",
    "system",
]


class NotKnown(Exception):
    """What NetGPT's history can't say of a device's table at a moment: it doesn't reach back that far, or wasn't read."""


# What a device answered when asked for a table: its rows, or the error it failed with. At a moment, what NetGPT's
# history says it answered then.
Answer = list[Any] | InventoryError | GuardError | PlatformError | NotKnown

# The record each table's kept rows are, by the table.
KEPT_AS: dict[str, type[BaseModel]] = {
    "lldp_neighbors": LldpNeighbor, "interfaces": Interface, "routes": Route, "bgp_sessions": BgpSession,
    "ospf_neighbors": OspfNeighbor, "ospf_interfaces": OspfInterface, "system": SystemInfo,
}
# How long the list of devices waits for one to say what it is, where NetGPT's history doesn't say: a device that doesn't
# answer holds the list up this long, rather than the minute a login can take.
SYSTEM_DEADLINE = 10.0
# Said when a table is asked for at a moment that NetGPT keeps no history of.
NO_PAST_HOSTS = (
    "NetGPT keeps no history of ARP and MAC tables, which change all the time, so it can't say how they were then. "
    "Ask for them now, without at."
)

T = TypeVar("T")


class RequestError(ValueError):
    """A request the engine refuses before asking any device, such as a network it may not sweep."""


class Forbidden(RequestError):
    """A command the person or program asking may not run: they have no operator role."""


commands = logging.getLogger(COMMANDS_LOG)


class SharedReads:
    """
    Devices' answers, kept for max_age seconds and handed to every request that asks
    within it, so frontends redrawing every poll don't each log in to every device. A
    request that arrives while a read is under way waits for that read. A failure is
    kept as long as an answer, so an unreachable device isn't asked again on every
    request.
    """

    def __init__(self, max_age: float, clock: Callable[[], float] = time.monotonic) -> None:
        self.max_age = max_age
        self.clock = clock
        self._reads: dict[tuple[Any, ...], tuple[float, asyncio.Future[Any]]] = {}

    async def read(self, key: tuple[Any, ...], fetch: Callable[[], Awaitable[T]]) -> tuple[T, float]:
        """The answer for a key, and when it was read: kept from a read in the last max_age seconds, or read now."""
        now = self.clock()
        kept = self._reads.get(key)
        if kept is None or now - kept[0] > self.max_age:
            # Forget what is too old to hand out, so asking for many keys doesn't keep them all.
            self._reads = {other: read for other, read in self._reads.items() if now - read[0] <= self.max_age}
            kept = self._reads[key] = (now, asyncio.ensure_future(fetch()))
        at, read = kept
        try:
            # A request that goes away doesn't cancel the read the others are waiting for.
            return await asyncio.shield(read), at
        except Exception:
            # Something no one anticipated went wrong: the next request reads again.
            if self._reads.get(key) is kept:
                del self._reads[key]
            raise


def once(errors: Sequence[DeviceError]) -> list[DeviceError]:
    """A device that can't be reached fails every query the same way; report it once."""
    return list({(error.device, error.error): error for error in errors}.values())


class Engine:
    """
    NetGPT's engine for one inventory. Platforms can be swapped out for testing.
    With a poller, it polls interface counters while a face holds it running, and
    can say what each port's traffic has been.
    """

    def __init__(
        self,
        inventory: Inventory,
        platforms: dict[str, type[Platform]] = PLATFORMS,
        statistics: Poller | None = None,
        shared: SharedReads | None = None,
        moment: float | None = None,
    ) -> None:
        self.inventory = inventory
        self.platforms = platforms
        self.statistics = statistics
        self.shared = shared
        # The moment, in seconds since the epoch, an engine at a moment (Engine.at) answers for: None for now.
        self.moment = moment
        # Each (device, table)'s snapshot current at the moment, read from the store once for the engine.
        self._kept: dict[tuple[str, str], Snapshot] | None = None
        self._recalling = asyncio.Lock()
        # When the oldest answer this engine was handed was read, on the shared reads' clock.
        self.oldest: float | None = None
        # Whose question the model is answering, for a page whose tools are in its own process: they reach the
        # engine with no request of their own to say who is asking.
        self.answering: Caller | None = None

    @contextlib.contextmanager
    def answering_for(self, caller: Caller | None) -> Iterator[None]:
        """Answer caller's question until the block ends: the page answers one question at a time."""
        self.answering = caller
        try:
            yield
        finally:
            self.answering = None

    def asking(self) -> Caller | None:
        """Who the engine is answering: the caller a face holds for its request, or else the one whose question it is."""
        return ASKING.get() or self.answering

    def _may_run(self, command: str) -> str:
        """Who is running command, for the log, once they are known to be allowed: Forbidden if they aren't."""
        caller = self.asking()
        if caller is None:
            return "a client with no login"
        if not caller.may_run:
            commands.warning("%s was refused %s", caller.name, command)
            raise Forbidden(
                f"{caller.name} may read the network but not run commands on its devices, such as {command}: that "
                f"needs the {OPERATOR} role."
            )
        return caller.name

    def reading(self, shared: SharedReads) -> Engine:
        """An engine for one request that reads through shared: the same inventory, platforms, and poller."""
        return Engine(self.inventory, self.platforms, self.statistics, shared)

    def at(self, when: str | None) -> Engine:
        """
        The engine as the network was at a moment, as history.moment reads when: every
        table as NetGPT last read it then, from the history the poller keeps. Itself,
        for now (when is None, blank, or "now"). Raises RequestError without history,
        or for a moment it can't read, still to come, or further back than it keeps.
        """
        if (when or "").strip().lower() in ("", "now"):
            return self
        # Without history, that is the answer, however the moment is written.
        poller = self.history()
        now = poller.now()
        try:
            moment = read_moment(when, now)
        except MomentError as error:
            raise RequestError(str(error)) from None
        if moment is None:
            return self
        if now - moment > poller.store.history_reach:
            raise RequestError(
                f"NetGPT keeps the tables' history for {duration(poller.store.history_reach)}, and {when} is further back."
            )
        past = Engine(self.inventory, self.platforms, self.statistics, moment=moment)
        past.answering = self.answering
        return past

    @contextlib.asynccontextmanager
    async def running(self) -> AsyncIterator[Engine]:
        """Poll in the background while the block runs, if the engine polls. Faces that hold it at once share one poller."""
        if self.statistics is None:
            yield self
            return
        async with self.statistics.running():
            yield self

    def devices(self) -> list[DeviceInfo]:
        """The inventory's devices, as a client may see them: no credentials."""
        return [
            DeviceInfo(name=device.name, platform=device.platform, host=device.host, role=device.role)
            for device in self.inventory.devices
        ]

    async def described(self, events: bool = True) -> DevicesAnswer:
        """
        The inventory's devices, each with what it says about itself (system): as the
        poller last read it, if it keeps the tables' history and has read it lately, or
        else read now, waiting no more than SYSTEM_DEADLINE for a device. A device whose
        system isn't known is listed all the same, with why in errors. changes says what
        changed in the devices' systems lately: a restart, a new version. events, first,
        says what is going on in the network (going_on), unless events is False.
        """
        known = await self.latest("system")
        missing = [device.name for device in self.inventory.devices if device.name not in known]
        known.update(zip(missing, await asyncio.gather(*(self.soon(name, "system") for name in missing))))
        items: list[DeviceInfo] = []
        errors: list[DeviceError] = []
        for device in self.devices():
            answer = known[device.name]
            if isinstance(answer, list):
                device = device.model_copy(update={"system": self.up(answer[0]) if answer else None})
            else:
                errors.append(DeviceError(device=device.name, error=str(answer)))
            items.append(device)
        return DevicesAnswer(
            events=await self.going_on() if events else [], items=items, errors=errors,
            changes=await self.recent(None, "system"),
        )

    async def going_on(self) -> list[str]:
        """
        What is going on in the network, for list_devices: each event (netgpt.events)
        still going on, as far back as the poller's readings reach, and each over in the
        last RECENT_CHANGES, a sentence each. Nothing at a moment, where the engine doesn't
        poll, or where the store can't say, which leaves the rest of the answer.
        """
        poller = self.statistics
        if self.moment is not None or poller is None:
            return []
        try:
            found = await happened(poller, math.inf, *await self.cabling())
        except StoreError as error:
            logger.warning("Reading what is going on failed: %s", error)
            return []
        return event_lines(found.events, poller.now(), RECENT_CHANGES)

    async def latest(self, table: Table) -> dict[str, Answer]:
        """
        Each device's table as the poller last read it, where that was lately: nothing
        without history or at a moment, and nothing for a device it hasn't read in the
        last three polls.
        """
        poller = self.statistics
        if self.moment is not None or poller is None or not poller.history:
            return {}
        now = poller.now()
        try:
            kept = await poller.store.snapshots(now, now, tables=[table])
        except StoreError as error:
            logger.warning("Reading the latest %s failed: %s", table, error)
            return {}
        return {
            snapshot.device: PlatformError(snapshot.error) if snapshot.error is not None
            else [KEPT_AS[table].model_validate(row) for row in snapshot.rows or []]
            for snapshot in kept if now - snapshot.seen <= poller.longest
        }

    async def soon(self, name: str, table: Table) -> Answer:
        """One device's answer to a table, or an error if it takes longer than SYSTEM_DEADLINE."""
        try:
            return await asyncio.wait_for(self.ask(name, table), SYSTEM_DEADLINE)
        except TimeoutError:
            return PlatformError(f"{name} didn't answer within {SYSTEM_DEADLINE:g} seconds.")

    def up(self, info: SystemInfo) -> SystemInfo:
        """
        A device's system with how long it had been up at the engine's moment, worked
        out from when it started where the history left the uptime out.
        """
        if info.uptime_seconds is not None or info.booted is None:
            return info
        moment = self.moment if self.moment is not None else self.statistics.now() if self.statistics else time.time()
        return info.model_copy(update={"uptime_seconds": max(0, int(moment - info.booted.timestamp()))})

    def is_management(self, device: str, interface: str) -> bool:
        """Whether an interface is on its device's management network, which the graphs keep apart."""
        pattern = self.platforms.get(self.inventory.get(device).platform, Platform).management_interfaces
        return pattern is not None and pattern.match(port_of(interface)) is not None

    async def read(self, name: str, table: Table, args: tuple[str, ...]) -> Answer:
        """One device's answer to a table, read now."""
        try:
            async with connect_to(self.inventory, name, self.platforms) as platform:
                return await getattr(platform, table)(*args)
        except EXPECTED_ERRORS as error:
            log = logger.debug if isinstance(error, UnsupportedError) else logger.info
            log("Query failed on %s: %s", name, error)
            return error

    async def recalled(self, name: str, table: Table, args: tuple[str, ...]) -> Answer:
        """
        One device's answer to a table at the engine's moment: its rows as NetGPT last
        read them at or before it, or why that isn't known. A table the device's platform
        doesn't read has no history, so it is unsupported then as now.
        """
        assert self.moment is not None
        poller = self.history()
        async with self._recalling:
            if self._kept is None:
                found = await poller.store.snapshots(self.moment, self.moment, tables=HISTORY)
                self._kept = {(kept.device, kept.table): kept for kept in found}
        then = f"{clock(self.moment, poller.now())} UTC"
        if table not in HISTORY:
            return UnsupportedError(f"NetGPT keeps no history of {name}'s {table}, so it can't say how it was at {then}.")
        kept = self._kept.get((name, table))
        if kept is None:
            if any(device == name for device, _ in self._kept):
                return UnsupportedError(f"{name}'s platform doesn't read {table}, so NetGPT has no history of it.")
            # Its history begins later, or it has never been read.
            return NotKnown(f"NetGPT kept nothing of {name}'s tables by {then}.")
        if self.moment - kept.seen > poller.longest:
            return NotKnown(
                f"NetGPT last read {name}'s {table} at {clock(kept.seen, poller.now())} UTC, "
                f"{ago(self.moment - kept.seen).removesuffix(' ago')} before {then}, so how it was then isn't known."
            )
        if kept.error is not None:
            return NotKnown(f"NetGPT couldn't read {name} at {then}: {kept.error}")
        rows = [KEPT_AS[table].model_validate(row) for row in kept.rows or []]
        # Routes are kept for every network instance at once, and asked for in one.
        return [row for row in rows if not args or getattr(row, "network_instance", None) == args[0]]

    async def ask(self, name: str, table: Table, *args: str) -> Answer:
        """
        One device's answer to a table: at the engine's moment, from the history; shared,
        if this engine shares reads; and read now if not.
        """
        if self.moment is not None:
            return await self.recalled(name, table, args)
        if self.shared is None:
            return await self.read(name, table, args)
        answer, at = await self.shared.read((name, table, args), lambda: self.read(name, table, args))
        self.oldest = at if self.oldest is None else min(self.oldest, at)
        return answer

    async def collect(
        self, devices: list[str] | None, table: Table, *args: str, optional: bool = False
    ) -> tuple[list[Any], list[DeviceError]]:
        """
        Ask every device named (or every device) for one table at once, keeping each
        one's failure as its error. optional: a platform that can't read the table yet
        answers with no rows and no error, for the graphs that can do without it.
        """
        # A name the inventory takes in another form (core1 for core1.example.net) is read, and shared, under its own.
        names = list(dict.fromkeys(self.inventory.name_of(name) for name in devices)) if devices else [
            device.name for device in self.inventory.devices
        ]
        items: list[Any] = []
        errors: list[DeviceError] = []
        for name, answer in zip(names, await asyncio.gather(*(self.ask(name, table, *args) for name in names))):
            if isinstance(answer, list):
                items.extend(answer)
            elif not (optional and isinstance(answer, UnsupportedError)):
                errors.append(DeviceError(device=name, error=str(answer)))
        return items, errors

    # The tables, from every device named, or every device, narrowed by the filters given (netgpt.filters). Each
    # filter is checked before any device is asked, and raises FilterError.

    async def lldp_neighbors(
        self, devices: list[str] | None = None, interface: list[str] | None = None
    ) -> TableAnswer[LldpNeighbor]:
        ports = filters.ports(interface)
        items, errors = await self.collect(devices, "lldp_neighbors")
        changes = await self.recent(devices, "lldp_neighbors", lambda row: filters.on_port(ports, row.get("interface")))
        kept = [item for item in items if filters.on_port(ports, item.interface)]
        return TableAnswer[LldpNeighbor](items=kept, errors=errors, changes=changes)

    async def interfaces(
        self, devices: list[str] | None = None, interface: list[str] | None = None, address: list[str] | None = None
    ) -> TableAnswer[Interface]:
        ports, networks = filters.ports(interface), filters.networks(address)
        items, errors = await self.collect(devices, "interfaces")
        kept = [item for item in items if filters.on_port(ports, item.name) and filters.on_networks(networks, item.addresses)]
        changes = await self.recent(devices, "interfaces", lambda row: (
            filters.on_port(ports, row.get("name")) and filters.on_networks(networks, row.get("addresses") or [])
        ))
        return TableAnswer[Interface](items=kept, errors=errors, changes=changes)

    async def mac_table(
        self,
        devices: list[str] | None = None,
        mac: list[str] | None = None,
        vlan: list[int] | None = None,
        interface: list[str] | None = None,
    ) -> Collection[MacEntry]:
        if self.moment is not None:
            raise RequestError(NO_PAST_HOSTS)
        parts, ports = filters.mac_parts(mac), filters.ports(interface)
        items, errors = await self.collect(devices, "mac_table")
        kept = [
            item for item in items
            if filters.has_mac(parts, item.mac) and (not vlan or item.vlan in vlan) and filters.on_port(ports, item.interface)
        ]
        return Collection[MacEntry](items=kept, errors=errors)

    async def arp_table(
        self,
        devices: list[str] | None = None,
        address: list[str] | None = None,
        mac: list[str] | None = None,
        interface: list[str] | None = None,
    ) -> Collection[ArpEntry]:
        if self.moment is not None:
            raise RequestError(NO_PAST_HOSTS)
        networks, parts, ports = filters.networks(address), filters.mac_parts(mac), filters.ports(interface)
        items, errors = await self.collect(devices, "arp_table")
        kept = [
            item for item in items
            if filters.in_networks(networks, item.ip_address) and filters.has_mac(parts, item.mac)
            and filters.on_port(ports, item.interface)
        ]
        return Collection[ArpEntry](items=kept, errors=errors)

    async def routes(
        self,
        devices: list[str] | None = None,
        network_instance: str = "default",
        destination: list[str] | None = None,
        protocol: list[str] | None = None,
    ) -> TableAnswer[Route]:
        destinations = filters.networks(destination)
        items, errors = await self.collect(devices, "routes", network_instance)
        kept = filters.forwarding([item for item in items if filters.of_protocol(protocol, item.protocol)], destinations)
        bears = filters.forwarding_changes(items, destinations)
        changes = await self.recent(devices, "routes", lambda row: (
            row.get("network_instance") == network_instance and filters.of_protocol(protocol, row.get("protocol") or "")
            and bears(row)
        ))
        return TableAnswer[Route](items=kept, errors=errors, changes=changes)

    async def bgp_sessions(self, devices: list[str] | None = None) -> TableAnswer[BgpSession]:
        items, errors = await self.collect(devices, "bgp_sessions")
        return TableAnswer[BgpSession](items=items, errors=errors, changes=await self.recent(devices, "bgp_sessions"))

    async def system(self, devices: list[str] | None = None) -> TableAnswer[SystemInfo]:
        items, errors = await self.collect(devices, "system")
        return TableAnswer[SystemInfo](
            items=[self.up(item) for item in items], errors=errors, changes=await self.recent(devices, "system")
        )

    async def ospf_neighbors(self, devices: list[str] | None = None) -> TableAnswer[OspfNeighbor]:
        items, errors = await self.collect(devices, "ospf_neighbors")
        return TableAnswer[OspfNeighbor](items=items, errors=errors, changes=await self.recent(devices, "ospf_neighbors"))

    async def ospf_interfaces(self, devices: list[str] | None = None, interface: list[str] | None = None) -> OspfInterfaces:
        """
        The OSPF interfaces, and the settings that keep routers sharing a network from
        being neighbors: on the networks of the interfaces asked for, if any are.
        """
        ports = filters.ports(interface)
        (items, ospf_errors), (found, interface_errors) = await asyncio.gather(
            self.collect(devices, "ospf_interfaces"),
            self.collect(devices, "interfaces", optional=True),
        )

        def asked(item: OspfInterface) -> bool:
            return filters.on_port(ports, item.interface)

        return OspfInterfaces(
            items=[item for item in items if asked(item)],
            errors=once(ospf_errors + interface_errors),
            mismatches=ospf_mismatches(found, items, about=asked),
            changes=await self.recent(devices, "ospf_interfaces", lambda row: filters.on_port(ports, row.get("interface"))),
        )

    # The graphs, and the paths through them.

    async def layer2(self) -> tuple[Topology, list[Interface]]:
        """
        The layer 2 graph, and every device's interfaces, which layer 3 and the path walk
        need too. At a moment, the graph has no hosts: ARP tables aren't kept. BGP's
        sessions only join the addresses of each router outside the inventory into one
        node, so a device whose sessions can't be read isn't an error of the graph's.
        """
        (neighbors, lldp_errors), (bindings, arp_errors), (macs, mac_errors), (found, interface_errors), (sessions, _) = (
            await asyncio.gather(
                self.collect(None, "lldp_neighbors"),
                self.collect(None, "arp_table", optional=self.moment is not None),
                self.collect(None, "mac_table", optional=True),
                self.collect(None, "interfaces", optional=True),
                self.collect(None, "bgp_sessions", optional=True),
            )
        )
        errors = once(lldp_errors + arp_errors + mac_errors + interface_errors)
        graph = build_topology(self.devices(), neighbors, bindings, errors, self.is_management, macs, found, sessions)
        return graph, found

    async def at_layer(self, topology: Topology, found: list[Interface], layer: Layer, network_instance: str) -> Topology:
        """The layer 2 graph redrawn at another layer, in one network instance."""
        if layer == "l2":
            return topology
        if layer == "l3":
            return build_l3(self.devices(), topology, found, self.is_management, network_instance)
        (ospf, interface_errors), (heard, neighbor_errors) = await asyncio.gather(
            self.collect(None, "ospf_interfaces"),
            self.collect(None, "ospf_neighbors"),
        )
        errors = once(topology.errors + interface_errors + neighbor_errors)
        return build_ospf(self.devices(), found, ospf, heard, errors, network_instance)

    async def topology(
        self, plane: PlaneChoice = "data", layer: Layer = "l2", network_instance: str = "default", focus: list[str] | None = None
    ) -> Topology:
        """
        The network as one graph at a layer, on a plane, or the part of it around the
        nodes and links named in focus (views.focused). Raises ViewError for a name
        the graph doesn't have.
        """
        graph = (await self.at_layer(*await self.layer2(), layer, network_instance)).on_plane(plane)
        return focused(graph, focus, plane) if focus else graph

    async def trace(
        self, source: str, destination: str, network_instance: str
    ) -> tuple[Topology, list[Interface], ForwardingPath]:
        """Trace a path, returning the layer 2 graph it was traced on, and the interfaces, as well."""
        (topology, found), (routes, failures) = await asyncio.gather(
            self.layer2(), self.collect(None, "routes", network_instance)
        )
        tables: dict[str, list[Route]] = {}
        for route in routes:
            tables.setdefault(route.device, []).append(route)
        # A switch with no interface in the network instance has no routing table there to read.
        answered = {interface.device for interface in found}
        present = {interface.device for interface in found if interface.network_instance == network_instance}
        unreadable = {
            failure.device: failure.error for failure in failures if failure.device in present or failure.device not in answered
        }
        return topology, found, trace_path(topology, tables, unreadable, source, destination, network_instance)

    async def forwarding_path(self, source: str, destination: str, network_instance: str = "default") -> ForwardingPath:
        """The path packets take from a source to a destination, read from the routing tables. Raises TraceError."""
        return (await self.trace(source, destination, network_instance))[2]

    async def view(
        self,
        title: str,
        focus: list[str] | None = None,
        highlight: list[str] | None = None,
        notes: dict[str, str] | None = None,
        plane: PlaneChoice = "data",
        layer: Layer = "l2",
        network_instance: str = "default",
        path: tuple[str, str] | None = None,
    ) -> View:
        """
        A view of the network at a layer, with the focus, highlight, and notes asked
        for, and the path between two points if asked. Raises ViewError for a name
        the graph doesn't have, and TraceError for a path it can't trace.
        """
        if path is not None:
            topology, found, traced = await self.trace(*path, network_instance)
        else:
            (topology, found), traced = await self.layer2(), None
        graph = await self.at_layer(topology, found, layer, network_instance)
        view = make_view(graph, title, focus or [], highlight or [], notes or {}, plane, traced)
        return view if self.moment is None else view.model_copy(update={"at": self.moment})

    # The polled counters.

    def poller(self) -> Poller:
        """The engine's poller. Raises RequestError if it doesn't poll."""
        if self.statistics is None:
            raise RequestError("NetGPT isn't polling interface counters.")
        return self.statistics

    async def traffic(
        self, devices: list[str] | None = None, minutes: float = 15, interface: list[str] | None = None
    ) -> Collection[InterfaceTraffic]:
        """
        Each port's traffic and errors over the window, on the ports asked for, and on
        a cable between two polled ports, what was lost on it each way. Raises
        StoreError if the store fails.
        """
        ports = filters.ports(interface)
        names = [self.inventory.name_of(name) for name in devices] if devices else None
        poller = self.poller()
        items, errors = await poller.traffic(names, minutes, *await self.cabling())
        kept = [item for item in items if filters.on_port(ports, item.interface)]
        return Collection[InterfaceTraffic](items=kept, errors=errors)

    async def cabled(self) -> dict[tuple[str, str], tuple[str, str]]:
        """
        Each polled port on a cable, as (device, port), and the port at the cable's other
        end: from every device's LLDP, not only the ones asked about, since a cable is
        found from either end. Where the poller keeps the tables' history, LLDP as it last
        read it, at most a poll old: a device it couldn't read lately is no likelier to
        answer now, and its cables are found from their far ends. Read now only when the
        poller has nothing (no history, or before its first poll).
        """
        known = await self.latest("lldp_neighbors")
        if known:
            neighbors = [row for answer in known.values() if isinstance(answer, list) for row in answer]
        else:
            neighbors, _ = await self.collect([device.name for device in self.inventory.devices], "lldp_neighbors",
                                              optional=True)
        return cables(neighbors, await self.poller().ports())

    async def bundled(self) -> set[tuple[str, str]]:
        """
        Each port in an aggregate, as (device, port), whose LACP a cable's loss allows
        for: from every device's interfaces, as cabled finds the cables from LLDP, as the
        poller last read them, or read now when it has nothing.
        """
        known = await self.latest("interfaces")
        if known:
            found = [row for answer in known.values() if isinstance(answer, list) for row in answer]
        else:
            found, _ = await self.collect([device.name for device in self.inventory.devices], "interfaces", optional=True)
        return {(interface.device, port_of(interface.name)) for interface in found if interface.aggregate}

    async def cabling(self) -> tuple[dict[tuple[str, str], tuple[str, str]], set[tuple[str, str]]]:
        """The cables between polled ports (cabled), and the ports in aggregates (bundled)."""
        found, bundled = await asyncio.gather(self.cabled(), self.bundled())
        return found, bundled

    async def events(self, devices: list[str] | None = None, minutes: float = 60) -> Events:
        """
        What happened on the network over the last minutes (netgpt.events): on the
        devices named, or every one, where a cable's loss counts for both its ends.
        Raises RequestError if the engine doesn't poll, InventoryError for a device not
        in the inventory, and StoreError if the store fails.
        """
        poller = self.poller()
        if minutes <= 0:
            raise RequestError("minutes is how far back to look, and more than 0.")
        names = {self.inventory.get(name).name for name in devices} if devices else None
        found = await happened(poller, minutes, *await self.cabling())
        if names is not None:
            found.events = [
                event for event in found.events
                if event.device in names or (event.far_end is not None and event.far_end.split(":", 1)[0] in names)
            ]
        return found

    # The history of the tables, which the poller reads every poll.

    def history(self) -> Poller:
        """The engine's poller, if it keeps the tables' history. Raises RequestError if it doesn't."""
        poller = self.poller()
        if not poller.history:
            raise RequestError("NetGPT keeps no history of the tables here: it polls the counters alone (--no-history).")
        return poller

    async def recent(self, devices: list[str] | None, table: str, keep: Callable[[Row], bool] | None = None) -> list[str]:
        """
        What changed lately in a table's rows that keep takes, on the devices asked for
        (or every one), as the model reads it: before the engine's moment, at one.
        Nothing, if the engine keeps no history. A store that can't say is no reason to
        fail the table's answer.
        """
        poller = self.statistics
        if poller is None or not poller.history:
            return []
        names = [self.inventory.name_of(name) for name in devices] if devices else None
        try:
            found = await poller.changes(names, RECENT_CHANGES / 60, [table], keep, until=self.moment)
        except StoreError as error:
            logger.warning("Reading what changed in %s failed: %s", table, error)
            return []
        return change_lines(found.changes, poller.now())

    async def changes(
        self, devices: list[str] | None = None, minutes: float = 60, tables: list[str] | None = None
    ) -> Changes:
        """
        What changed in the tables over the last minutes, on the devices and tables
        named (or every one), and the gaps in what is known. Raises RequestError without
        history or for a table it doesn't keep, InventoryError for a device not in the
        inventory, and StoreError if the store fails.
        """
        poller = self.history()
        if minutes <= 0:
            raise RequestError("minutes is how far back to look, and more than 0.")
        names = [self.inventory.get(name).name for name in devices] if devices else None
        if unknown := [table for table in tables or [] if table not in HISTORY]:
            raise RequestError(f"NetGPT keeps the history of {', '.join(HISTORY)}; not of {', '.join(unknown)}.")
        return await poller.changes(names, minutes, tables or None)

    async def link_port(self, name: str) -> str:
        """A link named device--device, as the first device's port on it (from LLDP); any other name as it is."""
        ends = [end.strip() for end in name.split("--")]
        if len(ends) != 2:
            return name
        known = {device.name for device in self.inventory.devices}
        if ends[0] not in known:
            ends.reverse()
        neighbors, _ = await self.collect([ends[0]], "lldp_neighbors")
        ports = [neighbor.interface for neighbor in neighbors if neighbor.neighbor == ends[1]]
        if not ports:
            raise ChartError(f"LLDP shows no link from {ends[0]} to {ends[1]}. Name a port as device:port instead.")
        return f"{ends[0]}:{ports[0]}"

    async def chart(self, title: str, ports: list[str], metric: Metric = "traffic", minutes: float = 15) -> Chart:
        """Ports' rates over the window, with links named device--device. Raises ChartError and StoreError."""
        poller = self.poller()
        return await poller.chart(title, [await self.link_port(name) for name in ports], metric, minutes)

    # Commands, each run when asked: read-only, on inventory devices, within the inventory's limits.

    async def show(self, device: str, command: str, max_chars: int = MAX_SHOW_CHARACTERS) -> CommandOutput:
        """
        One read-only CLI command's output, cut off after max_chars. Raises GuardError,
        InventoryError, and PlatformError.
        """
        who = self._may_run(f"show on {device}")
        # Refuse a command before resolving credentials or opening a connection.
        platform_for(self.inventory, device, self.platforms).policy.check(command)
        commands.info("%s ran show on %s: %s", who, device, command)
        async with connect_to(self.inventory, device, self.platforms) as platform:
            return await platform.show(command, max_chars)

    async def ping(self, device: str, destination: str, count: int = 3, network_instance: str = "default") -> PingResult:
        """Echo requests from a device, in one of its network instances. Raises InventoryError and PlatformError."""
        who = self._may_run(f"ping from {device}")
        commands.info("%s ran ping from %s to %s (network instance %s)", who, device, destination, network_instance)
        async with connect_to(self.inventory, device, self.platforms) as platform:
            return await platform.ping(destination, count, network_instance)

    async def ping_sweep(
        self,
        network: str,
        device: str | None = None,
        network_instance: str = "default",
        count: int | None = None,
        timeout: float = 1.0,
    ) -> list[PingResult]:
        """
        The addresses in a network that answer ICMP, from a device or from the NetGPT
        host. Only networks inside the inventory's sweep networks, and no more than
        the limits. Raises RequestError, InventoryError, and PlatformError.
        """
        who = self._may_run(f"ping_sweep of {network}")
        try:
            target = ipaddress.IPv4Network(network, strict=False)
        except ValueError as error:
            raise RequestError(str(error)) from None
        self.inventory.check_sweep(target)
        limit = MAX_SWEEP_ADDRESSES if device is None else MAX_DEVICE_SWEEP_ADDRESSES
        if target.num_addresses > limit:
            where = "" if device is None else " from a device"
            raise RequestError(f"{target} has {target.num_addresses} addresses; the limit{where} is {limit}.")
        addresses = [str(address) for address in target.hosts()] or [str(target.network_address)]
        commands.info("%s ran ping_sweep of %s from %s", who, target, device or "the NetGPT host")
        if device is not None:
            async with connect_to(self.inventory, device, self.platforms) as platform:
                results = await platform.ping_sweep(addresses, count or 1, network_instance)
            return [result for result in results if result.received]
        hosts = await icmplib.async_multiping(
            addresses, count=count or 2, timeout=timeout, privileged=False, concurrent_tasks=128
        )
        return [
            PingResult(
                source="netgpt", destination=host.address, sent=host.packets_sent, received=host.packets_received,
                rtt_avg_ms=host.avg_rtt,
            )
            for host in hosts
            if host.is_alive
        ]
