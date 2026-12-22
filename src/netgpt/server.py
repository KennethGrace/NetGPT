"""
The NetGPT MCP server is the engine's face for language model clients: it offers
what the engine reads and runs as read-only tools.

Every tool is read-only and reaches only the devices and networks named in the
inventory. Multi-device tools query devices concurrently and return a
Collection, so one unreachable device doesn't sink the whole answer. The engine
(netgpt.engine) does the work; this module says what each tool is for, accepts the
shapes small models send, and gives the model text to read. Only anticipated
failures (bad input, refused commands, device errors) are caught and reported.
Anything else is a bug and is allowed to fail loudly.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import inspect
import logging
import os
import re
import sys
import textwrap
from collections import Counter
from collections.abc import AsyncIterator, Callable, Iterable, Iterator, Mapping
from contextvars import ContextVar
from pathlib import Path
from typing import Annotated, Any, TypeVar

from mcp.server.context import CallNext, HandlerResult, ServerRequestContext
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import CallToolResult, TextContent, ToolAnnotations
from pydantic import BaseModel, BeforeValidator, Field
from pydantic.json_schema import SkipJsonSchema

from netgpt import __version__, roles
from netgpt.engine import MAX_SHOW_CHARACTERS, Engine, RequestError
from netgpt.filters import FilterError
from netgpt.forwarding import ForwardingPath, TraceError
from netgpt.guard import GuardError
from netgpt.history import HISTORY, HISTORY_HELP, RECENT_CHANGES, Changes, describe_changes
from netgpt.inventory import Inventory, InventoryError
from netgpt.platforms import PlatformError
from netgpt.primitives import (
    ArpEntry,
    BgpSession,
    Collection,
    CommandOutput,
    DeviceInfo,
    DevicesAnswer,
    Interface,
    InterfaceTraffic,
    LldpNeighbor,
    MacEntry,
    OspfInterfaces,
    OspfNeighbor,
    PingResult,
    Route,
    TableAnswer,
)
from netgpt.roles import CALLER_SCOPE, COMMANDS, Caller
from netgpt.statistics import (
    DEFAULT_INTERVAL, MAX_CHART_PORTS, RECENT_LOSS, Chart, ChartError, Metric, Poller, describe_chart, duration, poll_by_poll,
)
from netgpt.store import STORE_HELP, StoreError, check_store, open_store
from netgpt.topology import Layer, PlaneChoice, Topology
from netgpt.views import LAYER_NAMES, View, ViewError, describe, named

logger = logging.getLogger("netgpt")

INSTRUCTIONS = """\
NetGPT gives read-only access to the network devices in its inventory.
Call list_devices first: every other tool takes device names from that list and cannot reach anything else.
lldp_neighbors, interfaces, arp_table, mac_table, routes, bgp_sessions, ospf_interfaces, and ospf_neighbors
return typed records from every device in one call, with per-device errors alongside the results. Ask for
every device you need in one call, rather than one device at a time. topology merges them into one graph:
at layer 2 (the default) the cables, switches, and the port each host is plugged into; at layer 3 the
routers and the networks between them; as ospf, the OSPF adjacencies, areas, and costs, and what keeps a
missing adjacency from forming. forwarding_path follows the routing tables hop by hop to show where packets
from a source to a destination go, and where they are lost. Use show for anything the typed tools don't
cover; it accepts only read-only commands and says why when it refuses one.
"""

STATISTICS_INSTRUCTIONS = """\
interface_traffic reads the interface counters NetGPT polls every {interval:g} seconds: how much each port
sends and receives, now, on average, and at its busiest, how busy it is as a share of its speed, the
errors, discards, and link flaps counted, which output queues dropped packets for lack of room, and on a
cable between two devices NetGPT polls, how many packets one end sent that the other never counted
arriving, over a window that reaches back as far as {reach}.{events}
"""

# What the statistics' instructions add where list_devices opens with events.
EVENTS_INSTRUCTIONS = """ list_devices opens with events: what is going on
in the network, as NetGPT found it in what it polls, and what was over in the last {recent}."""

HISTORY_INSTRUCTIONS = """\
NetGPT reads the devices' tables every {interval:g} seconds too, and keeps what changed in them. The answers of
lldp_neighbors, interfaces, routes, bgp_sessions, ospf_neighbors, and ospf_interfaces say under changes what
changed in the rows asked for over the last {recent}: a neighbor that went (and so isn't listed), a route
that moved, a setting that changed, and when. changes says the same over any window, back as far as {reach}.
{takes_at} also take at: a moment, such as 15 minutes ago or 23:38:20
(UTC's clock, as changes gives it), to answer as the network was then, to compare with now.
"""

DISPLAY_INSTRUCTIONS = """\
The user sees a map of the network beside the chat. Call display whenever a picture helps: the
topology, where a host is attached, the path between two points, where a problem is. Focus on the
part of the network the answer is about and highlight the answer itself; the rest of the network
stays on the map, dimmed and pushed aside. For the way traffic goes between two points, give display a
path (source and destination) and the server traces it through the routing tables. layer 2 (the
default) draws the cabling: switches, and which port each host is plugged into. layer 3 draws the
routers and the networks between them, without the switches. Refer to the map in your answer rather
than describing every link in words.
"""

CHART_INSTRUCTIONS = """\
Call chart to draw ports' traffic, utilization, or errors over time in the conversation. The chart keeps
updating as NetGPT polls, so use it whenever the answer is about how busy something is, or how its errors
change, and refer to it rather than listing numbers. The map shows traffic too: beside each link, a lane
for each direction, colored by its share of the port's speed and labeled with its rate, and a warning sign
with a count on any port that counted errors in the last 5 minutes. Selecting a link or device charts it.
"""

# What list_devices' answer opens with, where the server polls.
LIST_EVENTS = (
    "The answer opens with events: what is going on in the network, as NetGPT found it in what it polls, and what was "
    "over in the last {recent}, a sentence each with when: a port down or flapping, busy, or counting errors, a cable "
    "losing packets{kept}."
)
# The events only the tables' history shows.
KEPT_EVENTS = ", an adjacency lost, a device unreachable or restarted"


def with_events(doc: str, statistics: Poller) -> str:
    """list_devices' description where its answer opens with events: its docstring, and what they are, in its style."""
    told = LIST_EVENTS.format(recent=duration(RECENT_CHANGES), kept=KEPT_EVENTS if statistics.history else "")
    lines = textwrap.wrap(told, 110)
    return doc.rstrip() + "".join(f"\n        {line}" for line in lines) + "\n        "


READ_ONLY = ToolAnnotations(read_only_hint=True, idempotent_hint=True, open_world_hint=True)

# What the engine refuses, and a device's failure, which the model reads as the tool's error. Anything else is a bug,
# and propagates as a crash.
ANTICIPATED = (
    InventoryError, GuardError, PlatformError, RequestError, FilterError, TraceError, ViewError, ChartError, StoreError,
)

# The most tokens netgpt-mcp sends in one answer unless told otherwise, under what MCP clients take (Claude Code's
# limit is 25,000).
DEFAULT_MAX_ANSWER = 20_000
# Over HTTP, a client that knows how much its model can take asks for its own limit in this header (asked_limit).
ANSWER_HEADER = "NetGPT-Max-Answer"

# Apart from digits, compact JSON is about 3 characters a token.
CHARACTERS_PER_TOKEN = 3


def tokens_in(text: str) -> int:
    """
    About how many tokens a model reads text as. A digit is a token of its own to
    qwen's and gemma's tokenizers, and addresses are mostly digits, so a table of
    them is far more tokens than its length suggests: the focused layer 2 graph of
    a /24 on the Nexus switches was 1.6 characters a token. Against qwen3.8's own
    count of the Nexus switches' answers, this is from 11% under (the topology's
    evidence) to 26% over (prose).
    """
    digits = len(text) - len(re.sub(r"\d", "", text))
    return digits + (len(text) - digits) // CHARACTERS_PER_TOKEN


@contextlib.contextmanager
def answered() -> Iterator[None]:
    """Turn what the engine anticipates going wrong into the error the model reads."""
    try:
        yield
    except ANTICIPATED as error:
        raise ToolError(str(error)) from error


def as_names(value: object) -> object:
    """
    Small models often pass one name where the schema asks for a list, and now and
    then an object keyed by the names. Accept both rather than spend a round trip
    on a validation error; the schema stays a list.
    """
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return list(value)
    return value


Names = Annotated[list[str] | None, BeforeValidator(as_names)]

# Small models ask one device at a time, a reply each, unless told plainly that one call covers them all.
DeviceNames = Annotated[
    Names, Field(description="The devices to query, from list_devices, all in this one call. Leave it out to query every device.")
]


def as_filter(value: object) -> object:
    """A filter's values: one value as a list of one, and blank values (models fill in every parameter) left out."""
    if isinstance(value, str | int | float):
        value = [value]
    elif isinstance(value, dict):
        value = list(value)
    if isinstance(value, list):
        value = [item for item in value if item is not None and str(item).strip()]
        return value or None
    return value


Ports = Annotated[
    list[str] | None,
    BeforeValidator(as_filter),
    Field(description="Only these ports: a name or an abbreviation (Ethernet1/9 or Eth1/9, port-channel2 or Po2, Vlan80). "
          "A port includes its subinterfaces."),
]
Macs = Annotated[
    list[str] | None,
    BeforeValidator(as_filter),
    Field(description="Only entries whose MAC holds one of these: a MAC address or any part of one, in any spelling "
          "(0200.c0ff.ee01, 02:00:c0:ff:ee:01, or c0ff)."),
]


Minutes = Annotated[float, Field(description="How far back to look, in minutes: 60 is an hour, 1440 a day, 10080 a week.")]


def as_moment(value: object) -> object:
    """A number given for a moment, as text, for the engine to read or refuse with what it takes."""
    if isinstance(value, int | float) and not isinstance(value, bool):
        return str(value)
    return value


MOMENT = "how long ago (15 minutes ago), or a time on UTC's clock as changes gives it (23:38:20, or 2026-12-11 23:38:20)"
At = Annotated[
    str | None,
    BeforeValidator(as_moment),
    Field(description=f"To see the table as it was at a moment, from the history NetGPT keeps: {MOMENT}. Each device's "
          "rows are as NetGPT last read them then. Leave it out for now."),
]
GraphAt = Annotated[
    str | None,
    BeforeValidator(as_moment),
    Field(description=f"To see it as it was at a moment, from the tables as NetGPT last read them then: {MOMENT}. ARP and "
          "MAC tables aren't kept, so hosts aren't known then. Leave it out for now."),
]
# For the tables NetGPT keeps no history of (ARP and MAC): not offered, but refused if sent, since the SDK would
# otherwise drop it and answer for now as if for then.
UnkeptAt = Annotated[SkipJsonSchema[str | None], BeforeValidator(as_moment)]

ToolFunction = TypeVar("ToolFunction", bound=Callable[..., Any])


def without_at(tool: ToolFunction) -> ToolFunction:
    """
    A tool without its at parameter, for a server whose engine keeps no history of the tables: the model isn't shown a
    parameter it could only be refused for. The SDK reads a tool's parameters from its signature.
    """
    signature = inspect.signature(tool, eval_str=True)
    tool.__signature__ = signature.replace(  # type: ignore[attr-defined]
        parameters=[parameter for parameter in signature.parameters.values() if parameter.name != "at"]
    )
    return tool


ChartPorts = Annotated[
    list[str],
    BeforeValidator(as_names),
    Field(description="Ports as device:port (leaf1:ethernet-1/49), links as device--device, or devices for all their ports."),
]


def tally(values: Iterable[object], most: int = 8) -> str:
    """How many of each value, the commonest first: "Vlan80 95, Vlan254 60, and 12 others"."""
    counts = Counter(str(value) for value in values)
    shown = ", ".join(f"{value} {count:,}" for value, count in counts.most_common(most))
    others = len(counts) - most
    return shown + (f", and {others:,} others" if others > 0 else "")


def asked_limit(headers: Mapping[str, str] | None, default: int | None) -> int | None:
    """
    The most tokens one answer may have, as a request's ANSWER_HEADER asks: a whole number, or 0 for no limit. Without
    the header (or headers: stdio has none), the default. Raises ValueError for anything else in it.
    """
    asked = None if headers is None else headers.get(ANSWER_HEADER)
    if asked is None:
        return default
    if not (asked := asked.strip()).isascii() or not asked.isdigit():
        raise ValueError(f"{ANSWER_HEADER} is the most tokens one answer may have: a whole number, or 0 for no limit.")
    return int(asked) or None


def fitted(answer: Any, limit: int | None, summary: Callable[[], str]) -> Any:
    """
    The answer, if it fits in limit tokens as the model reads it (compact JSON). If
    not, the error says how big it is, what it holds (summary), and how to ask for
    less, so the model's next call can, rather than filling its context.
    """
    if limit is None:
        return answer
    size = tokens_in(answer.model_dump_json())
    if size <= limit:
        return answer
    raise ToolError(
        f"The answer is about {size:,} tokens, more than the {limit:,} one answer may have here, so none of it was sent. "
        f"{summary()}"
    )


class PathEnds(BaseModel):
    """The two ends of a path to trace."""

    source: str
    destination: str


def as_path_ends(value: object) -> object:
    """Accept [source, destination] as well as the object."""
    if isinstance(value, list | tuple) and len(value) == 2:
        return {"source": value[0], "destination": value[1]}
    return value


def without_commands(method: str, answer: HandlerResult, caller: Caller) -> HandlerResult:
    """
    The answer for a caller who may not run commands: the tool list without them, and the instructions saying why,
    so a model working for them spends no reply on a command it would be refused.
    """
    if method == "tools/list" and isinstance(answer, BaseModel) and hasattr(answer, "tools"):
        return answer.model_copy(update={"tools": [tool for tool in answer.tools if tool.name not in COMMANDS]})
    if method == "tools/list" and isinstance(answer, dict) and isinstance(answer.get("tools"), list):
        return {**answer, "tools": [tool for tool in answer["tools"] if tool.get("name") not in COMMANDS]}
    # The instructions come with the server's description: initialize's answer, or server/discover's.
    if isinstance(answer, BaseModel) and hasattr(answer, "instructions"):
        return answer.model_copy(update={"instructions": f"{answer.instructions or ''}{caller.withheld}\n"})
    if isinstance(answer, dict) and "instructions" in answer:
        return {**answer, "instructions": f"{answer['instructions'] or ''}{caller.withheld}\n"}
    return answer


def build_server(engine: Engine, display: bool = False, max_answer: int | None = None, events: bool = True) -> MCPServer:
    """
    Build the MCP server on an engine. display adds the tool that draws the network;
    only offer it to a client that can show the drawing. If the engine polls, the
    server keeps it polling while a client is connected, and offers interface_traffic
    to read the counters. max_answer is the most tokens one answer may have (as
    tokens_in counts them): a table or graph bigger than that is refused with what it
    holds and how to narrow it, and show's output is cut off there. Over HTTP, a
    client may ask for its own limit in ANSWER_HEADER, which holds for its request.
    Where the engine polls, list_devices opens with what is going on in the network
    (Engine.going_on); events=False leaves it out, and the model is told what it was
    told before there were events, so a game can play with and without them.
    """


    def by_device(items: list[Any]) -> str:
        return tally((item.device for item in items), most=len(engine.inventory.devices))

    statistics = engine.statistics
    # Whether list_devices opens with what is going on: only where the server polls, since an empty list where it
    # doesn't would read as nothing going on.
    telling = events and statistics is not None
    instructions = (
        INSTRUCTIONS
        + (
            STATISTICS_INSTRUCTIONS.format(
                interval=statistics.interval, reach=duration(statistics.reach),
                events=EVENTS_INSTRUCTIONS.format(recent=duration(RECENT_CHANGES)) if telling else "",
            )
            if statistics
            else ""
        )
        + (
            HISTORY_INSTRUCTIONS.format(
                interval=statistics.interval, recent=duration(RECENT_CHANGES), reach=duration(statistics.store.history_reach),
                takes_at="Those six tables, topology, forwarding_path, and display" if display
                else "Those six tables, topology, and forwarding_path",
            )
            if statistics is not None and statistics.history
            else ""
        )
        + (DISPLAY_INSTRUCTIONS if display else "")
        + (CHART_INSTRUCTIONS if display and statistics else "")
    )

    @contextlib.asynccontextmanager
    async def polling(_: MCPServer) -> AsyncIterator[dict[str, Any]]:
        async with engine.running():
            yield {}

    # The limit the request being answered asked for, if its client asked.
    asked: ContextVar[int | None] = ContextVar("asked")

    def limit() -> int | None:
        """The most tokens one answer to this request may have."""
        return asked.get(max_answer)

    async def asking(context: ServerRequestContext[Any, Any], call_next: CallNext) -> HandlerResult:
        """
        Hold the limit a request asks for while it is answered, and who is asking, where the gate in front of the
        tools said (netgpt.service.ToolsGate): the middleware wraps the handler's call.
        """
        held = asked.set(asked_limit(getattr(context.request, "headers", None), max_answer))
        caller = getattr(context.request, "scope", {}).get(CALLER_SCOPE)
        try:
            if caller is None:
                return await call_next(context)
            with roles.asking(caller):
                answer = await call_next(context)
            return answer if caller.may_run else without_commands(context.method, answer, caller)
        finally:
            asked.reset(held)

    server = MCPServer(
        name="netgpt", version=__version__, instructions=instructions, lifespan=polling, middleware=[asking]
    )

    def as_was(tool: ToolFunction) -> ToolFunction:
        """A tool that answers for a moment (at) where the engine keeps the tables' history, and for now alone elsewhere."""
        return tool if statistics is not None and statistics.history else without_at(tool)

    async def list_devices() -> DevicesAnswer:
        """
        List the devices NetGPT can query, with their platform, address, and role, and what each says about itself
        (system): the hostname it goes by, its hardware model, operating system and version, serial number, when it
        last started, and how long it has been up. A device that couldn't say is listed all the same, with why under
        errors.
        """
        with answered():
            return await engine.described()

    async def list_devices_alone() -> TableAnswer[DeviceInfo]:
        """list_devices where the server doesn't tell the model what is going on: as it answered before there were events."""
        with answered():
            answer = await engine.described(events=False)
        return TableAnswer[DeviceInfo](items=answer.items, errors=answer.errors, changes=answer.changes)

    if telling:
        assert statistics is not None
        server.tool(annotations=READ_ONLY, description=with_events(list_devices.__doc__ or "", statistics))(list_devices)
    else:
        server.tool(name="list_devices", annotations=READ_ONLY, description=list_devices.__doc__)(list_devices_alone)

    @server.tool(annotations=READ_ONLY)
    async def show(device: str, command: str) -> CommandOutput:
        """
        Run one read-only CLI command on a device and return its text output.
        The command is in the device's own CLI, which may not be Cisco's:
        list_devices gives each device's platform. Where a typed tool covers the
        question, use it instead. Commands that could change the device, write
        files, or chain several commands together are refused, with the reason.
        """
        with answered():
            most = limit()
            return await engine.show(
                device, command, MAX_SHOW_CHARACTERS if most is None else min(MAX_SHOW_CHARACTERS, most * CHARACTERS_PER_TOKEN)
            )

    @server.tool(annotations=READ_ONLY)
    @as_was
    async def lldp_neighbors(devices: DeviceNames = None, interface: Ports = None, at: At = None) -> TableAnswer[LldpNeighbor]:
        """
        Return every device's LLDP adjacencies: which interface is cabled to which remote system and port.
        One call covers every device; name devices only to leave the others out.
        """
        with answered():
            found = await engine.at(at).lldp_neighbors(devices, interface)
            return fitted(found, limit(), lambda: (
                f"It holds {len(found.items):,} LLDP neighbors: {by_device(found.items)}. "
                "Ask again for less, with interface or fewer devices."
            ))

    @server.tool(annotations=READ_ONLY)
    @as_was
    async def interfaces(
        devices: DeviceNames = None,
        interface: Ports = None,
        address: Annotated[
            list[str] | None,
            BeforeValidator(as_filter),
            Field(description="Only the interfaces on these: an address (the interface whose network holds it, "
                  "such as a host's gateway) or a network (192.0.2.0/24)."),
        ] = None,
        at: At = None,
    ) -> TableAnswer[Interface]:
        """
        Return each device's logical interfaces: the network instance (VRF or bridge) each is in,
        whether it routes or bridges, its IPv4 and IPv6 addresses, whether it is up, and the aggregate
        (port-channel) a port is a member of. network_instance is null for a subinterface in no network
        instance: nothing passes through it, whether it is up or not. It is null for a port in an aggregate
        too, which carries what its aggregate does.
        One call covers every device; name devices only to leave the others out.
        """
        with answered():
            found = await engine.at(at).interfaces(devices, interface, address)
            return fitted(found, limit(), lambda: (
                f"It holds {len(found.items):,} interfaces: {by_device(found.items)}; by network instance, "
                f"{tally(item.network_instance for item in found.items)}. Ask again for less, with interface (a name or "
                "an abbreviation), address (an address or a network: the interfaces on it), or fewer devices."
            ))

    @server.tool(annotations=READ_ONLY)
    async def mac_table(
        devices: DeviceNames = None,
        mac: Macs = None,
        vlan: Annotated[
            list[int] | None,
            BeforeValidator(as_filter),
            Field(description="Only entries in these VLANs, on platforms that keep a MAC table per VLAN."),
        ] = None,
        interface: Ports = None,
        at: UnkeptAt = None,
    ) -> Collection[MacEntry]:
        """
        Return every device's layer 2 forwarding (MAC table) entries, per network instance: which port each MAC
        address is behind, in which VLAN.
        One call covers every device; name devices only to leave the others out.
        """

        def summary() -> str:
            vlans = [item.vlan for item in found.items if item.vlan is not None]
            instances = (item.network_instance for item in found.items)
            groups = f"by VLAN, {tally(vlans)}" if vlans else f"by network instance, {tally(instances)}"
            return (
                f"It holds {len(found.items):,} MAC entries: {by_device(found.items)}; {groups}. Ask again for less, "
                "with mac (a MAC address or any part of one, in any spelling), vlan, interface, or fewer devices."
            )

        with answered():
            found = await engine.at(at).mac_table(devices, mac, vlan, interface)
            return fitted(found, limit(), summary)

    @server.tool(annotations=READ_ONLY)
    async def arp_table(
        devices: DeviceNames = None,
        address: Annotated[
            list[str] | None,
            BeforeValidator(as_filter),
            Field(description="Only addresses in these: an address, or a network (192.0.2.0/24)."),
        ] = None,
        mac: Macs = None,
        interface: Ports = None,
        at: UnkeptAt = None,
    ) -> Collection[ArpEntry]:
        """
        Return every device's ARP bindings of IPv4 addresses to MAC addresses, and the interface each was heard on.
        One call covers every device; name devices only to leave the others out.
        """
        with answered():
            found = await engine.at(at).arp_table(devices, address, mac, interface)
            return fitted(found, limit(), lambda: (
                f"It holds {len(found.items):,} ARP entries: {by_device(found.items)}; by interface, "
                f"{tally(item.interface for item in found.items)}. Ask again for less, with address (an address or a "
                "network), mac, interface, or fewer devices."
            ))

    @server.tool(annotations=READ_ONLY)
    @as_was
    async def routes(
        devices: DeviceNames = None,
        network_instance: str = "default",
        destination: Annotated[
            list[str] | None,
            BeforeValidator(as_filter),
            Field(description="Only the routes for these: an address or a network. For each, the route every device "
                  "forwards it by (the longest match, or a default route), and every route inside it."),
        ] = None,
        protocol: Annotated[
            list[str] | None,
            BeforeValidator(as_filter),
            Field(description="Only routes from these protocols, as the device names them or by their start: ospf, "
                  "bgp, static, direct, local."),
        ] = None,
        at: At = None,
    ) -> TableAnswer[Route]:
        """
        Return every device's routes in one network instance (VRF): IPv4, and IPv6 where the platform reads it.
        To see how a device reaches an address or network, give it as destination.
        One call covers every device; name devices only to leave the others out.
        """
        with answered():
            found = await engine.at(at).routes(devices, network_instance, destination, protocol)
            return fitted(found, limit(), lambda: (
                f"It holds {len(found.items):,} routes in {network_instance}: {by_device(found.items)}; by protocol, "
                f"{tally(item.protocol for item in found.items)}. Ask again for less, with destination (an address or a "
                "network: the route each device forwards it by, and the routes inside it), protocol, or fewer devices."
            ))

    @server.tool(annotations=READ_ONLY)
    @as_was
    async def bgp_sessions(devices: DeviceNames = None, at: At = None) -> TableAnswer[BgpSession]:
        """
        Return every device's BGP sessions, in every network instance: the peer's address and router ID (the
        same on every session with one router, whichever address each uses), the AS the device is configured
        to expect the peer in (peer_as: a peer whose OPEN names another AS is refused, Bad Peer As, so a
        change to peer_as is a change to this device's configuration, not the peer's), the session's
        description, the local address and AS the session uses, its state, the last error and when it was (a
        device keeps it after the session comes back up), the address families it carries, and how many
        prefixes it received and sent. Only an Established session exchanges routes; Active means it is trying
        to connect and failing. One call covers every device; name devices only to leave the others out.
        """
        with answered():
            found = await engine.at(at).bgp_sessions(devices)
        return fitted(found, limit(), lambda: (
            f"It holds {len(found.items):,} BGP sessions: {by_device(found.items)}. Ask again for fewer devices."
        ))

    @server.tool(annotations=READ_ONLY)
    @as_was
    async def ospf_neighbors(devices: DeviceNames = None, at: At = None) -> TableAnswer[OspfNeighbor]:
        """
        Return every device's OSPF neighbors: the interface and area each is heard on, its router ID and
        address, and the adjacency's state. Only a full adjacency exchanges routes. A neighbor that should be
        there and isn't sends no hellos this router accepts: compare both ends with ospf_interfaces.
        One call covers every device; name devices only to leave the others out.
        """
        with answered():
            found = await engine.at(at).ospf_neighbors(devices)
        return fitted(found, limit(), lambda: (
            f"It holds {len(found.items):,} OSPF neighbors: {by_device(found.items)}. Ask again for fewer devices."
        ))

    @server.tool(annotations=READ_ONLY)
    @as_was
    async def ospf_interfaces(devices: DeviceNames = None, interface: Ports = None, at: At = None) -> OspfInterfaces:
        """
        Return the interfaces each device runs OSPF on: the area and its type (normal, stub, or nssa), network
        type, cost, whether it is passive, its authentication (none, or the algorithm, such as md5, and the
        keychain), hello and dead intervals, MTU, the DR and BDR of a broadcast network, and how many neighbors
        it hears. Two routers on a link become neighbors only when their areas, area types, network types,
        authentication, and timers match and neither end is passive; mismatched MTUs stop them in exstart.
        mismatches names, for each network two of the devices share, the settings their ends disagree on, and
        how the other OSPF interfaces are set, which says which end is set unlike the rest.
        Authentication keys are never read, so two ends with the same algorithm can still disagree on the key.
        Each end's cost is its own direction's.
        One call covers every device; name devices only to leave the others out.
        """
        with answered():
            found = await engine.at(at).ospf_interfaces(devices, interface)
            return fitted(found, limit(), lambda: (
                f"It holds {len(found.items):,} OSPF interfaces, {sum(item.passive for item in found.items):,} of them "
                f"passive, and {len(found.mismatches):,} mismatches: {by_device(found.items)}. Ask again for less, with "
                "interface or fewer devices."
            ))

    if statistics is not None:

        @server.tool(
            annotations=READ_ONLY,
            description=(
                "Return each port's traffic and errors over the last minutes, from the interface counters NetGPT polls "
                f"every {statistics.interval:g} seconds: megabits per second in and out between the latest two polls, the "
                "same as a percent of the port's speed, the average over the window, the busiest interval's rates, "
                "the errors, discards, and link flaps counted, each output queue that dropped packets for lack of "
                "room (queue_drops: which queue and forwarding class, and what share of its packets), and on a port "
                "cabled to another device NetGPT polls (cable), what was lost on the cable each way: packets one end "
                "counted sending that the other never counted arriving (lost_in, lost_out), which no error or discard "
                f"counter shows, with the window's last {RECENT_LOSS / 60:g} minutes on their own (recent) to tell a "
                "loss going on now from one that stopped. Use it to find busy or saturated links, links that drop, lose, or damage packets, and "
                "congested queues. It looks back as "
                f"far as {duration(statistics.reach)}. One call covers every device; name devices only to leave the "
                "others out."
            ),
        )
        async def interface_traffic(
            devices: DeviceNames = None, minutes: Minutes = 15, interface: Ports = None
        ) -> Collection[InterfaceTraffic]:
            with answered():
                found = await engine.traffic(devices, minutes, interface)
                return fitted(found, limit(), lambda: (
                    f"It holds {len(found.items):,} ports: {by_device(found.items)}. Ask again for less, with interface "
                    "or fewer devices."
                ))

    if statistics is not None and statistics.history:

        @server.tool(
            name="changes",
            annotations=READ_ONLY,
            description=(
                "Say what changed in the devices' tables over the last minutes, from the history NetGPT keeps by reading "
                f"them every {statistics.interval:g} seconds: each LLDP neighbor, interface, route, BGP session, OSPF "
                "neighbor, and OSPF interface that came, went, or changed, which fields changed from what to what, "
                "and when (between two of NetGPT's reads), oldest first, with any time a device couldn't be read. Use "
                "it to find what changed before or when a problem began. It looks back as far as "
                f"{duration(statistics.store.history_reach)}. One call covers every device; name devices only to leave "
                "the others out."
            ),
        )
        async def changes(
            devices: DeviceNames = None,
            minutes: Minutes = 60,
            tables: Annotated[
                list[str] | None,
                BeforeValidator(as_filter),
                Field(description=f"Only these tables: some of {', '.join(HISTORY)}. Leave it out for every one."),
            ] = None,
        ) -> Annotated[CallToolResult, Changes]:
            with answered():
                found = await engine.changes(devices, minutes, tables)
            told = describe_changes(found, statistics.now())
            most = limit()
            if most is not None and tokens_in(told) > most:
                raise ToolError(
                    f"The answer is about {tokens_in(told):,} tokens, more than the {most:,} one answer may have here, so "
                    f"none of it was sent. It holds {len(found.changes):,} changes: by device, "
                    f"{tally(change.device for change in found.changes)}; by table, "
                    f"{tally(change.table for change in found.changes)}. Ask again for less, with fewer minutes, "
                    "tables, or devices."
                )
            # The model reads the changes in sentences; a client that wants the records has them as structured content.
            return CallToolResult(content=[TextContent(type="text", text=told)], structured_content=found.model_dump(mode="json"))

    @server.tool(annotations=READ_ONLY)
    @as_was
    async def topology(
        plane: PlaneChoice = "data",
        layer: Layer = "l2",
        network_instance: str = "default",
        focus: Annotated[
            list[str] | None,
            BeforeValidator(as_filter),
            Field(description="The nodes the question is about: devices, hosts by address or MAC, networks (the hosts "
                  "on them), or links (a--b, or device:interface). The answer is then those, every link that touches "
                  "them, and the nodes at those links' far ends, without their evidence. Leave it out for the whole graph."),
        ] = None,
        at: GraphAt = None,
    ) -> Topology:
        """
        Return the network as a graph merged from every device's LLDP, ARP, and MAC tables,
        interfaces, and BGP sessions, with the evidence for every node and link. layer l2 (the
        default) is the cabling: devices, neighbors outside the inventory, shared segments, and
        hosts on the switch port their MAC is behind. A neighbor is heard by LLDP, or is a router
        BGP peers with: one node for its router ID, at every address its peers reach it at, labeled
        with the sessions' description, and joined to a node for its AS when several such routers
        are in one. layer l3 is the routing in one network instance: routers, the networks
        (subnets) they are on, and the hosts on those networks; switches drop out, and a network
        between just two routers is a link between them. layer ospf is OSPF in one network
        instance: the routers that run it and the areas each is in, an adjacency between each pair
        of neighbors with each end's area, cost, and state, and the networks advertised from passive
        interfaces. Two OSPF interfaces on one network that aren't full neighbors are a link too, and
        its problems say what keeps them apart. The data plane is the default; the management network
        rarely matters to a question. To find where a host is plugged in, focus on it.
        """

        def summary() -> str:
            kinds = {"device": "devices", "neighbor": "neighbors outside the inventory", "as": "autonomous systems",
                     "host": "hosts", "segment": "shared segments", "subnet": "networks"}
            counts = Counter(node.kind for node in graph.nodes)
            held = ", ".join(f"{counts[kind]:,} {name}" for kind, name in kinds.items() if counts[kind])
            if focus:
                # An address can be a switch's own, and then the focus is the whole switch: say so.
                came_to = [
                    f"{name} is {' and '.join(sorted(nodes))}" for name, nodes in named(graph, focus).items() if nodes != {name}
                ]
                stood = f" In it, {'; '.join(came_to)}." if came_to else ""
                return (
                    f"Around that focus, it holds {held}, and {len(graph.links):,} links.{stood} Focus on fewer nodes, or "
                    "on a host or link rather than a switch."
                )
            return (
                f"The graph {LAYER_NAMES[layer]} holds {held}, and {len(graph.links):,} links. Ask again with focus: the "
                "devices, hosts (by address or MAC), networks, or links the question is about. The answer then holds "
                "those, every link that touches them, and what is at the far ends."
            )

        with answered():
            graph = await engine.at(at).topology(plane, layer, network_instance, focus)
            return fitted(graph, limit(), summary)

    @server.tool(annotations=READ_ONLY)
    @as_was
    async def forwarding_path(
        source: str, destination: str, network_instance: str = "default", at: GraphAt = None
    ) -> ForwardingPath:
        """
        Work out the path packets take from a source to a destination by following each
        device's routing table: the route that matches at every hop, the interface the
        packet leaves by, and where the path ends, delivered or lost (no route, a loop, a
        next hop nothing answers for). The source is a device, a host's address, or any
        address on a network a device is connected to; the destination is an IPv4 address.
        Nothing is sent on the network: the path is read from the devices' state.
        """
        with answered():
            return await engine.at(at).forwarding_path(source, destination, network_instance)

    if display:

        @server.tool(name="display", annotations=READ_ONLY)
        @as_was
        async def display_view(
            title: str,
            focus: Names = None,
            highlight: Names = None,
            path: Annotated[PathEnds | None, BeforeValidator(as_path_ends)] = None,
            notes: dict[str, str] | None = None,
            plane: PlaneChoice = "data",
            layer: Layer = "l2",
            network_instance: str = "default",
            at: GraphAt = None,
        ) -> Annotated[CallToolResult, View]:
            """
            Draw the network on the user's map. The whole network is always drawn: nodes in
            focus move to the centre, and everything else stays on the map, dimmed and pushed
            aside. Omit focus to show the whole network. highlight marks the answer itself.
            path takes a source and a destination: the server traces the way packets go
            between them through the routing tables and highlights it hop by hop, with
            where it is lost if it is. layer l2 (the default) draws the cabling and switches;
            l3 draws routers and the networks (subnets) between them, in network_instance; ospf
            draws OSPF's adjacencies with their costs and areas, and links that should be
            adjacencies but aren't.
            Name nodes by device name, host address, or network (192.168.12.0/24), and links
            by their two nodes (leaf1--spine1) or by one end (leaf1:ethernet-1/49). notes
            attach a few words to a node or link, keyed by its name.
            """
            ends = (path.source, path.destination) if path is not None else None
            with answered():
                view = await engine.at(at).view(title, focus, highlight, notes, plane, layer, network_instance, ends)
            # The model reads a summary; the page draws the view from the structured content.
            return CallToolResult(
                content=[TextContent(type="text", text=describe(view))],
                structured_content=view.model_dump(mode="json"),
            )

    if display and statistics is not None:

        @server.tool(
            name="chart",
            annotations=READ_ONLY,
            description=(
                "Draw a chart in the conversation of ports' rates over the last minutes. It keeps updating every "
                f"{statistics.interval:g} seconds as NetGPT polls. Name ports as device:port (leaf1:ethernet-1/49), a "
                "link as device--device for the first device's port on it, or a device for all its ports except "
                f"management; up to {MAX_CHART_PORTS} ports. metric is traffic "
                "(Mbit/s in and out, the default), percent (of each port's speed), or errors (errors and discards in "
                "each interval between polls, in and out). Over a window longer than "
                f"{duration(poll_by_poll(statistics.interval))}, each point is the average over 5 minutes or more, "
                f"and errors are counted per point. It looks back as far as {duration(statistics.reach)}."
            ),
        )
        async def chart(
            title: str, ports: ChartPorts, metric: Metric = "traffic", minutes: Minutes = 15
        ) -> Annotated[CallToolResult, Chart]:
            with answered():
                drawn = await engine.chart(title, ports, metric, minutes)
            # The model reads a summary; the page draws the chart from the structured content.
            return CallToolResult(
                content=[TextContent(type="text", text=describe_chart(drawn))],
                structured_content=drawn.model_dump(mode="json"),
            )

    @server.tool(annotations=READ_ONLY)
    async def ping(device: str, destination: str, count: int = 3, network_instance: str = "default") -> PingResult:
        """
        Ping an IPv4 address from a device, inside one of its network instances
        (VRFs), and return how many replies came back. Use this to test reachability
        through the network itself.
        """
        with answered():
            return await engine.ping(device, destination, count, network_instance)

    @server.tool(annotations=READ_ONLY)
    async def ping_sweep(
        network: str,
        device: str | None = None,
        network_instance: str = "default",
        count: int | None = None,
        timeout: float = 1.0,
    ) -> list[PingResult]:
        """
        Ping every address in an IPv4 network and return the addresses that answered.
        Name a device to sweep from it, inside one of its network instances (VRFs): that
        reaches the networks behind the device, and fills its ARP table (and switches'
        MAC tables) on the way, so topology can place what answered. Without a device,
        the sweep runs from the NetGPT host itself, which may reach only the management
        network. Only networks inside the inventory's sweep networks are allowed, up to
        /22 from the NetGPT host and /24 from a device, where each ping is slower. count
        is echo requests per address: 2 from the NetGPT host and 1 from a device unless
        given. timeout applies to sweeps from the NetGPT host.
        """
        with answered():
            return await engine.ping_sweep(network, device, network_instance, count, timeout)

    return server


def main() -> None:
    """Run the NetGPT MCP server over stdio."""
    parser = argparse.ArgumentParser(description="Serve NetGPT's read-only network tools over MCP (stdio).")
    parser.add_argument(
        "--inventory",
        type=Path,
        default=os.environ.get("NETGPT_INVENTORY"),
        help="Path to the inventory YAML file (default: $NETGPT_INVENTORY).",
    )
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=DEFAULT_INTERVAL,
        help="Seconds between polls of every device's interface counters, which interface_traffic reads. "
        "0 turns polling, and the tool, off (default: %(default)g).",
    )
    parser.add_argument("--store", metavar="memory|URL", help=STORE_HELP)
    parser.add_argument("--no-history", dest="history", action="store_false", help=HISTORY_HELP)
    parser.add_argument(
        "--max-answer",
        type=int,
        default=DEFAULT_MAX_ANSWER,
        help="The most tokens one tool answer may have, counting each digit as one. A bigger table or graph is refused "
        "with what it holds and the filters that narrow it. 0 for no limit (default: %(default)s).",
    )
    parser.add_argument("--log-level", default="INFO", help="Logging level, written to stderr.")
    args = parser.parse_args()
    if args.inventory is None:
        parser.error("--inventory is required (or set NETGPT_INVENTORY).")
    if args.poll_interval < 0:
        parser.error("--poll-interval can't be negative; 0 turns polling off.")

    # stdout carries the MCP protocol, so logs must go to stderr.
    logging.basicConfig(level=args.log_level, stream=sys.stderr)
    inventory = Inventory.load(Path(args.inventory))
    statistics = None
    if args.poll_interval > 0:
        try:
            store = open_store(args.store)
            # Find out now if the store can't be used, rather than when the first client connects.
            asyncio.run(check_store(store))
        except StoreError as error:
            parser.error(str(error))
        statistics = Poller(inventory, interval=args.poll_interval, store=store, history=args.history)
    server = build_server(Engine(inventory, statistics=statistics), max_answer=args.max_answer or None)
    server.run("stdio")
