"""
The views module turns what the model wants to show into a view of the network:
the graph, with every node and link marked as focus, near the focus, or context.

Devices supply the facts (the topology, and the forwarding path read from their
routing tables). The model supplies only editorial choices: which parts of the
graph to focus on and highlight, and short notes. It names graph elements, and
every name is checked against the graph before anything is drawn.
"""

from __future__ import annotations

import ipaddress
import re
from collections import Counter, defaultdict
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, Field

from netgpt.filters import MAC_SPELLING
from netgpt.forwarding import ForwardingPath
from netgpt.primitives import DeviceError
from netgpt.topology import Layer, LinkEnd, PlaneChoice, Topology, TopologyLink, TopologyNode, mac_key, port_of

Emphasis = Literal["focus", "near", "context"]

# The ways a view may name a link by its two nodes: leaf1--spine1, leaf1 <-> spine1, leaf1 → spine1.
LINK_SEPARATOR = re.compile(r"\s*(?:<-+>|-{2,}>?|->|↔|→|—|–)\s*")

# A graph with more nodes than this is too big to list every one in a refusal: its hosts and networks are counted.
LISTED_NODES = 40


class ViewError(ValueError):
    """A view named graph elements that aren't there."""


class View(BaseModel):
    """
    A drawing of the network: the graph on one plane, with what the model chose to
    show. Every node and link has an emphasis: focus (what the view is about), near
    (one hop from the focus), or context (everything else, kept on screen but
    pushed aside). With nothing focused, the whole graph is in focus.
    """

    title: str
    layer: Layer = "l2"
    plane: PlaneChoice
    nodes: list[TopologyNode]
    links: list[TopologyLink]
    emphasis: dict[str, Emphasis] = Field(description="The emphasis of every node and link, by ID.")
    highlight: list[str] = Field(default_factory=list, description="IDs of the highlighted nodes and links.")
    notes: dict[str, str] = Field(default_factory=dict, description="Notes on nodes and links, by ID.")
    path: ForwardingPath | None = Field(None, description="The forwarding path the view shows, if it shows one.")
    trouble: list[str] = Field(default_factory=list, description="IDs of the nodes where the path is lost.")
    errors: list[DeviceError] = Field(default_factory=list)
    at: float | None = Field(
        None,
        description="The moment the view shows the network as it was, in seconds since the epoch, from NetGPT's history "
        "of its tables: with no hosts, since ARP and MAC tables aren't kept. null for the network now.",
    )


def called(node: TopologyNode) -> str:
    """A node's name, with its label beside it where that is another name for it: a BGP peer's description."""
    return f"{node.id} ({node.label})" if node.kind == "neighbor" and node.label != node.id else node.id


class _Resolver:
    """Finds the graph elements a view names, and collects the names it can't find."""

    def __init__(self, graph: Topology) -> None:
        self.graph = graph
        self.unknown: list[str] = []
        self.nodes = {node.id.lower(): node.id for node in graph.nodes}
        # An address more than one node holds, such as a gateway address a pair of switches share, names them all.
        self.holders: dict[str, set[str]] = defaultdict(set)
        for node in graph.nodes:
            for address in node.addresses:
                self.nodes.setdefault(address.lower(), node.id)
                self.holders[address.lower()].add(node.id)
        # A device or neighbor by its name without the domain (core1 for core1.example.net), when only one has it.
        short: dict[str, list[str]] = defaultdict(list)
        for node in graph.nodes:
            first = node.id.split(".")[0].lower()
            if node.kind in ("device", "neighbor") and first != node.id.lower() and not MAC_SPELLING.match(first):
                short[first].append(node.id)
        for first, ids in short.items():
            if len(ids) == 1:
                self.nodes.setdefault(first, ids[0])
        # A BGP peer outside the inventory by its label (the sessions' description), and an AS as AS 64500.
        labels: dict[str, list[str]] = defaultdict(list)
        for node in graph.nodes:
            if node.kind in ("neighbor", "as") and node.label.lower() != node.id.lower():
                labels[node.label.lower()].append(node.id)
        for label, ids in labels.items():
            if len(ids) == 1:
                self.nodes.setdefault(label, ids[0])
        self.macs: dict[str, str] = {}
        for node in graph.nodes:
            for mac in node.macs:
                self.macs.setdefault(mac_key(mac), node.id)
        self.links = {link.id.lower(): link.id for link in graph.links}

    def node(self, name: str) -> str | None:
        """A node by its name, one of its addresses, or one of its MACs in any spelling."""
        if (found := self.nodes.get(name.strip().lower())) is not None:
            return found
        if MAC_SPELLING.match(name.strip()) and len(mac := mac_key(name)) == 12:
            return self.macs.get(mac)
        return None

    def within(self, name: str) -> set[str]:
        """The hosts, neighbors, and networks inside a network the graph has no node for."""
        try:
            network = ipaddress.ip_network(name.strip(), strict=False) if "/" in name else None
        except ValueError:
            return set()
        if network is None:
            return set()
        found = set()
        for node in self.graph.nodes:
            if node.kind == "subnet":
                try:
                    if ipaddress.ip_network(node.id).subnet_of(network):  # type: ignore[arg-type]
                        found.add(node.id)
                except (ValueError, TypeError):
                    continue
            elif node.kind in ("host", "neighbor"):
                for address in node.addresses:
                    try:
                        if ipaddress.ip_address(address) in network:
                            found.add(node.id)
                    except ValueError:
                        continue
        return found

    def end(self, name: str) -> tuple[str, str | None] | None:
        """A node, or one end of a link written node:interface, as (node, port)."""
        if (node := self.node(name)) is not None:
            return node, None
        node_name, colon, interface = name.strip().partition(":")
        if colon and (node := self.node(node_name)) is not None:
            return node, port_of(interface.strip()).lower()
        return None

    @staticmethod
    def touches(end: LinkEnd, wanted: tuple[str, str | None]) -> bool:
        node, port = wanted
        return end.node == node and (port is None or (end.interface is not None and port_of(end.interface).lower() == port))

    def find(self, name: str) -> tuple[set[str], set[str]]:
        """The nodes and links one name refers to; records the name as unknown if nothing."""
        if (node := self.node(name)) is not None:
            # A node's own ID names it alone; an address names every node that holds it.
            key = name.strip().lower()
            return ({node} if key == node.lower() else {node} | self.holders.get(key, set())), set()
        if (link := self.links.get(name.strip().lower())) is not None:
            return set(), {link}
        parts = LINK_SEPARATOR.split(name.strip())
        if len(parts) == 2 and None not in (ends := [self.end(part) for part in parts]):
            # Either end may come first, and each may be a node or a node:interface.
            first, second = ends
            between = {
                link.id
                for link in self.graph.links
                if (self.touches(link.a, first) and self.touches(link.b, second))
                or (self.touches(link.b, first) and self.touches(link.a, second))
            }
            if between:
                return set(), between
            self.unknown.append(f"{name!r} (no link between {first[0]} and {second[0]})")
            return set(), set()
        if (port := self.end(name)) is not None and port[1] is not None:
            at = {link.id for link in self.graph.links if self.touches(link.a, port) or self.touches(link.b, port)}
            if at:
                return set(), at
        if inside := self.within(name):
            return inside, set()
        self.unknown.append(repr(name))
        return set(), set()

    def refusal(self, plane: PlaneChoice) -> ViewError:
        """The error for the names it couldn't find, with the names there are."""
        graph = self.graph
        listed = [
            node for node in graph.nodes if len(graph.nodes) <= LISTED_NODES or node.kind in ("device", "neighbor", "as")
        ]
        counted = Counter(node.kind for node in graph.nodes if node not in listed)
        kinds = {"host": "hosts", "segment": "shared segments", "subnet": "networks"}
        rest = ", ".join(f"{count} {kinds[kind]}" for kind, count in counted.items())
        named = ", ".join(called(node) for node in listed) + (f", and {rest}, named by address" if rest else "")
        return ViewError(
            f"There is nothing on the {plane} plane {LAYER_NAMES[graph.layer]} called {', '.join(self.unknown)}. "
            f"Its nodes are: {named}. Name a host by its address or MAC, the hosts on a network by the network, "
            "and a link by its two nodes (a--b) or by one end (device:interface)."
        )

    def find_all(self, names: Iterable[str]) -> tuple[set[str], set[str]]:
        nodes: set[str] = set()
        links: set[str] = set()
        for name in names:
            found_nodes, found_links = self.find(name)
            nodes |= found_nodes
            links |= found_links
        return nodes, links


def _routed(graph: Topology, path: ForwardingPath) -> tuple[set[str], set[str]]:
    """
    A path traced through the cabling, drawn on the layer 3 graph: the routers and
    hosts it passes, and the networks it crosses between them. Switches aren't on
    the layer 3 graph, so the path goes straight across them.
    """
    present = {node.id for node in graph.nodes}
    subnets = {node.id for node in graph.nodes if node.kind == "subnet"}
    hops = {hop.node: hop for hop in path.hops}
    touching: dict[str, list[tuple[TopologyLink, LinkEnd, LinkEnd]]] = defaultdict(list)
    for link in graph.links:
        touching[link.a.node].append((link, link.a, link.b))
        touching[link.b.node].append((link, link.b, link.a))

    def onward(node: str, seen: tuple[str, ...] = ()) -> list[str]:
        """The next nodes on the layer 3 graph, looking past switches."""
        found: list[str] = []
        for after in hops[node].next if node in hops else []:
            if after in present:
                found.append(after)
            elif after not in seen:
                found += onward(after, (*seen, after))
        return found

    nodes = present & set(path.nodes)
    links: set[str] = set()
    for hop in path.hops:
        if hop.node not in present:
            continue
        for after in onward(hop.node):
            direct = [link for link, _, there in touching[hop.node] if there.node == after]
            if direct:
                links.add(direct[0].id)
                continue
            # Through a network both are on, the one the packet leaves by if there are several.
            shared = [
                (link, here, there.node)
                for link, here, there in touching[hop.node]
                if there.node in subnets and any(other.node == after for _, _, other in touching[there.node])
            ]
            leaving = [step for step in shared if step[1].interface in hop.interfaces]
            for link, _, subnet in (leaving or shared)[:1]:
                links.add(link.id)
                links |= {other_link.id for other_link, _, other in touching[subnet] if other.node == after}
                nodes |= {subnet, after}
    return nodes, links


# How a refusal names the layer it looked at.
LAYER_NAMES = {"l2": "at layer 2", "l3": "at layer 3", "ospf": "in the OSPF view"}


def make_view(
    topology: Topology,
    title: str,
    focus: list[str],
    highlight: list[str],
    notes: dict[str, str],
    plane: PlaneChoice = "data",
    path: ForwardingPath | None = None,
) -> View:
    """
    Check a view's names against the graph and work out the emphasis of every
    element. A forwarding path is highlighted exactly, hop by hop, with each hop's
    decision as its note unless the model wrote one.
    """
    graph = topology.on_plane(plane)
    resolver = _Resolver(graph)
    focus_nodes, focus_links = resolver.find_all(focus)
    lit_nodes, lit_links = resolver.find_all(highlight)
    noted: dict[str, str] = {}
    for name, note in notes.items():
        found_nodes, found_links = resolver.find(name)
        for element in found_nodes | found_links:
            noted[element] = note
    if resolver.unknown:
        raise resolver.refusal(plane)

    by_id = {link.id: link for link in graph.links}

    def ends(links: set[str]) -> set[str]:
        return {end.node for link_id in links for end in (by_id[link_id].a, by_id[link_id].b)}

    def between(nodes: set[str]) -> set[str]:
        return {link.id for link in graph.links if link.a.node in nodes and link.b.node in nodes}

    # A link's ends are part of what it names, and a link between two named nodes is named too.
    lit_nodes |= ends(lit_links)
    lit_links |= between(lit_nodes)
    focus_nodes |= lit_nodes | ends(focus_links)
    focus_links |= lit_links | between(focus_nodes)
    trouble: list[str] = []
    if path is not None:
        # Exactly the links the packet crosses: a link between two hops it doesn't use stays unlit.
        if graph.layer == "l2":
            on_path = {node.id for node in graph.nodes} & set(path.nodes)
            crossed = set(by_id) & set(path.links)
        else:
            on_path, crossed = _routed(graph, path)
        lit_nodes |= on_path
        lit_links |= crossed
        focus_nodes |= on_path
        focus_links |= crossed
        for hop in path.hops:
            if hop.node in on_path:
                noted.setdefault(hop.node, hop.note)
        trouble = [node for node in path.trouble if node in on_path]

    emphasis: dict[str, Emphasis] = {}
    if not focus_nodes:
        emphasis = {element: "focus" for element in [node.id for node in graph.nodes] + list(by_id)}
    else:
        touching = {link.id for link in graph.links if link.a.node in focus_nodes or link.b.node in focus_nodes}
        near_nodes = ends(touching) - focus_nodes
        for node in graph.nodes:
            emphasis[node.id] = "focus" if node.id in focus_nodes else "near" if node.id in near_nodes else "context"
        for link in graph.links:
            emphasis[link.id] = "focus" if link.id in focus_links else "near" if link.id in touching else "context"

    return View(
        title=title.strip() or "The network",
        layer=graph.layer,
        plane=plane,
        nodes=graph.nodes,
        links=graph.links,
        emphasis=emphasis,
        highlight=sorted(lit_nodes | lit_links),
        notes=noted,
        path=path,
        trouble=trouble,
        errors=graph.errors,
    )


def named(topology: Topology, names: Iterable[str]) -> dict[str, set[str]]:
    """The nodes each name stands for (a link's, its two ends), to say what a focus came to."""
    resolver = _Resolver(topology)
    found: dict[str, set[str]] = {}
    for name in names:
        nodes, links = resolver.find(name)
        found[name] = nodes | {end.node for link in topology.links if link.id in links for end in (link.a, link.b)}
    return found


def focused(topology: Topology, names: list[str], plane: PlaneChoice = "data") -> Topology:
    """
    The part of a graph a question is about: the nodes and links named, every link
    that touches one of those nodes, and the nodes at those links' far ends, without
    their evidence (focus on one to have it). Names are those a view takes. Raises
    ViewError for a name the graph doesn't have.
    """
    resolver = _Resolver(topology)
    nodes, links = resolver.find_all(names)
    if resolver.unknown:
        raise resolver.refusal(plane)
    nodes |= {end.node for link in topology.links if link.id in links for end in (link.a, link.b)}
    touching = links | {link.id for link in topology.links if link.a.node in nodes or link.b.node in nodes}
    near = {end.node for link in topology.links if link.id in touching for end in (link.a, link.b)} - nodes
    return Topology(
        layer=topology.layer,
        nodes=[node if node.id in nodes else node.model_copy(update={"evidence": []})
               for node in topology.nodes if node.id in nodes | near],
        links=[link for link in topology.links if link.id in touching],
        errors=topology.errors,
    )


def describe(view: View) -> str:
    """Tell the model what the user now sees, in a few lines."""
    focused = [called(node) for node in view.nodes if view.emphasis[node.id] == "focus"]
    aside = sum(1 for node in view.nodes if view.emphasis[node.id] == "context")
    layer = {
        "l2": "layer 2 (cables, switches, and where hosts are plugged in)",
        "l3": "layer 3 (routers and the networks between them)",
        "ospf": "OSPF (adjacencies, with each end's area and cost, and the networks advertised)",
    }
    planes = "all planes" if view.plane == "all" else f"the {view.plane} plane"
    lines = [
        f'The user now sees "{view.title}": {planes} {"as" if view.layer == "ospf" else "at"} {layer[view.layer]}, '
        f"{len(view.nodes)} nodes and {len(view.links)} links."
    ]
    if view.at is not None:
        lines.append(
            f"It shows the network as it was at {datetime.fromtimestamp(view.at, UTC):%Y-%m-%d %H:%M:%S} UTC, from "
            "NetGPT's history of its tables, and the page says so. ARP and MAC tables aren't kept, so it has no hosts."
        )
    if len(focused) == len(view.nodes):
        lines.append("Nothing is singled out; the whole graph is in focus.")
    else:
        dimmed = f" {aside} other node{'s are' if aside != 1 else ' is'} dimmed and pushed aside." if aside else ""
        lines.append(f"In focus: {', '.join(focused)}.{dimmed}")
    lit_nodes = [called(node) for node in view.nodes if node.id in view.highlight]
    lit_links = sum(1 for link in view.links if link.id in view.highlight)
    if lit_nodes or lit_links:
        between = f" and {lit_links} link{'s' if lit_links != 1 else ''}" if lit_links else ""
        lines.append(f"Highlighted: {', '.join(lit_nodes) or 'no nodes'}{between}.")
    if view.path is not None:
        lines.append(f"Forwarding path, {view.path.outcome}: {view.path.summary()}")
    one_sided = [link.id for link in view.links if link.one_sided]
    if one_sided:
        lines.append(f"Only one end reports these links: {', '.join(one_sided)}.")
    for link in view.links:
        if link.problems:
            lines.append(f"{link.id}: {' '.join(link.problems)}")
    if view.errors:
        lines.append(f"Could not query: {', '.join(sorted({error.device for error in view.errors}))}.")
    return "\n".join(lines)
