"""
Let a gremlin loose in the lab. It breaks one thing on purpose, keeps what it broke
to itself, and puts it back when asked. Meanwhile, ask NetGPT why the network is
misbehaving, and see whether it finds the fault. (lab/game.py plays this with a
model and keeps score.)

The gremlin writes configuration over SR Linux's JSON-RPC API with the lab's login.
It is a lab tool, apart from NetGPT, which stays read-only: the model never sees the
gremlin or what it did. It reads OSPF and BGP through NetGPT's own drivers, to tell
when a lab is whole, so routers on other platforms count too.

It knows three labs: the fabric (lab/netgpt.clab.yml, static routes), the WAN
(lab/wan/wan.clab.yml, OSPF across three sites), and the enterprise lab
(lab/enterprise/enterprise.clab.yml: an HQ campus, a datacenter, branches on two
carriers, and the internet), each with faults of its own. In the enterprise lab it
breaks only the SR Linux devices. Run it from the repository root with the lab
deployed:

    python lab/gremlin.py break             # break something at random and print the complaint
    python lab/gremlin.py break --fault loop
    python lab/gremlin.py reveal            # say what it broke
    python lab/gremlin.py repair            # put it back
    python lab/gremlin.py check             # dry-run every fault; nothing is committed
    python lab/gremlin.py --lab wan break   # the same, in the WAN lab
    python lab/gremlin.py --lab wan break --pair             # two faults at once, from the lab's pairs
    python lab/gremlin.py --lab wan break --fault mtu hello  # or two named ones
    python lab/gremlin.py --lab wan break --anywhere         # a fault wherever it can go, not its usual place
    python lab/gremlin.py --lab wan break --fault passive@hq-dc:ethernet-1/1.0
    python lab/gremlin.py --lab enterprise break --fault peeras

Each WAN fault has a usual place, and variants: the same mistake on another
interface or router, with the complaint its symptoms would bring. A fault always
in one place can be remembered rather than found.

One WAN fault isn't configuration: loss, a cable that loses some of what one end
sends. The gremlin puts netem on that end's port from inside its container, beneath
SR Linux, which needs the docker group (a tmux server started before you joined it
lacks it: sg docker -c '...'). Nothing is down and no setting differs, so only the
interface counters at both ends of the cable show it. A lab deployed on another
machine is reached through that machine's Docker: set NETGPT_LAB_DOCKER as
DOCKER_HOST would name it (ssh://user@host).

What it broke is kept in the lab's .gremlin.json until it is repaired.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import re
import shlex
import subprocess
import sys
import time
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, NamedTuple

import httpx

from netgpt.inventory import Inventory
from netgpt.platforms import PlatformError, connect

VALID = "All changes are valid."
DISCARDED = "All changes have been discarded. Leaving candidate mode."
OSPF = "/ network-instance default protocols ospf instance main"
# The Docker a lab's containers run on, when that isn't this machine's, as DOCKER_HOST names it: ssh://user@host.
LAB_DOCKER = "NETGPT_LAB_DOCKER"


class GremlinError(Exception):
    pass


@dataclass(frozen=True)
class Evidence:
    """
    A fact that decides a fault, as NetGPT's tools tell it to the model: a tool call
    the complaint would lead an engineer to make, and patterns that all match one
    record of its answer once the fault is broken. A record is a row, change, or event
    of a table's answer (part names which list: items, changes, events), or a line of
    a command's output. The healthy lab should say nothing that matches, or the fact
    can't tell the model what broke. lab/evidence.py checks it, with no model.
    """

    fact: str
    tool: str
    says: tuple[str, ...]
    arguments: dict[str, Any] = field(default_factory=dict, hash=False)
    part: str | None = None

    def found_in(self, records: Iterable[str]) -> str | None:
        """The first record that every one of the patterns matches, or None."""
        return next((record for record in records if all(re.search(pattern, record) for pattern in self.says)), None)


@dataclass(frozen=True)
class Fault:
    """
    One way to break the lab. The complaint is what a user would report: symptoms
    only, and several faults share one. The answer is the cause. A diagnosis finds
    the fault when it names the device and, from each group of clues, at least one.
    """

    name: str
    device: str
    breaks: tuple[str, ...]
    repairs: tuple[str, ...]
    complaint: str
    answer: str
    clues: tuple[tuple[str, ...], ...]
    # Seconds the break takes to show everywhere, the slowest of its variants when it was broken live. A routing
    # protocol notices some faults only when a timer runs out, and an adjacency one end gives up at once can stay
    # full at the other until its dead interval (40 seconds) runs out.
    takes: float = 0.0
    # Where in the lab it is, for a fault with variants: a device and an interface, area, or prefix.
    where: str = ""
    # What its symptoms touch, for pairing variants: "wan" changes the paths between sites and leaves everything
    # reachable; "dc" cuts a datacenter off. Faults with neither don't pair.
    effect: str = ""
    # Shell commands run in the device's container, beneath its network OS, for what no configuration does: a cable
    # that loses packets. They break and repair alongside breaks and repairs, which are SR Linux CLI.
    container_breaks: tuple[str, ...] = ()
    container_repairs: tuple[str, ...] = ()
    # For a fault in a cable rather than a device: the device at each end, the sender first. Blaming either end is
    # blaming the cable.
    link: tuple[str, str] | None = None
    # Whether its evidence is in the interface counters NetGPT polls, so the game has to poll, and give the counters
    # time to show it.
    polled: bool = False
    # The facts that decide it, and where the tools tell them.
    evidence: tuple[Evidence, ...] = ()

    @property
    def key(self) -> str:
        """The name of this variant: the fault's name and where it is, such as passive@hq-dc:ethernet-1/1.0."""
        return f"{self.name}@{self.where}" if self.where else self.name


class Probe(NamedTuple):
    """A ping from an SR Linux device that answers when its lab is whole."""

    device: str
    destination: str
    # One of the device's addresses to ping from, or None for the address facing the destination.
    source: str | None = None
    network_instance: str = "default"


@dataclass(frozen=True)
class Lab:
    """
    A lab the gremlin knows: its inventory, the hosts complaints name (they aren't in
    the inventory, so NetGPT knows them only by address), the probes that all answer
    when it is whole, its faults, and where it keeps what it broke.
    """

    name: str
    inventory: Path
    hosts: dict[str, str]
    # Pings (device, destination, source address or None, and a network instance if not the default) that all
    # answer when the lab is whole. They also refill ARP and MAC tables a repair emptied.
    probes: tuple[Probe | tuple[str, str, str | None], ...]
    faults: dict[str, Fault]
    state: Path
    # How many full OSPF neighbors each router has when the lab is whole. OSPF routes around a broken
    # adjacency, so pings alone can't tell it is back.
    adjacencies: dict[str, int] = field(default_factory=dict)
    # How many established BGP sessions each router has when the lab is whole, every network instance's.
    sessions: dict[str, int] = field(default_factory=dict)
    # Seconds a repaired lab may take to be whole again. BGP takes longer than OSPF: a session that comes back
    # has to open, then carry its routes on through the carriers and the WAN.
    settles: float = 90.0
    # Pings per probe: a lab whose datapath drops the odd packet gets a few tries.
    tries: int = 1
    # Faults to break together, on different devices, whose complaints don't contradict each other. Broken
    # anywhere, the first is a variant that changes the paths between sites and the second one that cuts a
    # datacenter off, which leave each other's symptoms alone.
    pairs: tuple[tuple[str, str], ...] = ()
    # Every place each fault can go, by name, its usual place first.
    variants: dict[str, tuple[Fault, ...]] = field(default_factory=dict)
    # What containerlab names a device's container, before the device's name: clab-, then the lab's name.
    containers: str = ""
    # Routers outside the inventory that a diagnosis may blame: a carrier's, say. The inventory names the rest.
    outside: tuple[str, ...] = ()


FABRIC_HOSTS = {"host1": "192.168.11.2", "host2": "192.168.12.2", "host3": "192.168.12.3"}

FABRIC_FAULTS = {
    fault.name: fault
    for fault in [
        Fault(
            name="port-down",
            device="leaf2",
            breaks=("set / interface ethernet-1/1 admin-state disable",),
            repairs=("set / interface ethernet-1/1 admin-state enable",),
            complaint="host2 and host3 can't reach host1, though they can still reach each other.",
            answer="leaf2's ethernet-1/1, its port toward switch1, is administratively down.",
            clues=(("ethernet-1/1", "e1-1"), ("down", "disabled", "shut")),
        ),
        Fault(
            name="renumbered",
            device="leaf2",
            breaks=(
                "delete / interface ethernet-1/1 subinterface 0 ipv4 address 192.168.12.1/24",
                "set / interface ethernet-1/1 subinterface 0 ipv4 address 192.168.21.1/24",
            ),
            repairs=(
                "delete / interface ethernet-1/1 subinterface 0 ipv4 address 192.168.21.1/24",
                "set / interface ethernet-1/1 subinterface 0 ipv4 address 192.168.12.1/24",
            ),
            complaint="host2 and host3 can't reach host1, though they can still reach each other.",
            answer=(
                "leaf2's ethernet-1/1.0 has 192.168.21.1/24 where 192.168.12.1/24 belongs (12 and 21 swapped), "
                "so host2 and host3 have lost their gateway."
            ),
            clues=(("192.168.21",),),
        ),
        Fault(
            name="unplugged",
            device="switch1",
            breaks=("delete / network-instance lan interface ethernet-1/2.0",),
            repairs=("set / network-instance lan interface ethernet-1/2.0",),
            complaint="host2 can't reach anything, not even host3. host3 is fine.",
            answer="switch1's ethernet-1/2.0, host2's port, is no longer in the lan mac-vrf, so nothing bridges host2's traffic.",
            clues=(("ethernet-1/2", "e1-2"),),
        ),
        Fault(
            name="blackhole",
            device="spine1",
            breaks=(
                "set / network-instance default next-hop-groups group null admin-state enable",
                "set / network-instance default next-hop-groups group null blackhole generate-icmp false",
                "set / network-instance default static-routes route 192.168.12.0/24 next-hop-group null",
            ),
            repairs=(
                "set / network-instance default static-routes route 192.168.12.0/24 next-hop-group leaf2",
                "delete / network-instance default next-hop-groups group null",
            ),
            complaint="host1 can't reach host2 or host3, and they can't reach host1.",
            answer="spine1 discards traffic for 192.168.12.0/24: its static route points at next-hop group null, a blackhole.",
            clues=(("blackhole", "black hole", "null", "discard", "drop"),),
        ),
        Fault(
            name="loop",
            device="spine1",
            breaks=("set / network-instance default static-routes route 192.168.12.0/24 next-hop-group leaf1",),
            repairs=("set / network-instance default static-routes route 192.168.12.0/24 next-hop-group leaf2",),
            complaint="host1 can't reach host2 or host3, and they can't reach host1.",
            answer=(
                "spine1's static route for 192.168.12.0/24 points at leaf1 instead of leaf2. leaf1's route for "
                "192.168.0.0/16 is as it should be, and sends the traffic back to spine1: a routing loop."
            ),
            clues=(("loop",),),
        ),
        Fault(
            name="no-way-back",
            device="leaf1",
            breaks=("delete / network-instance default static-routes route 192.168.0.0/16",),
            repairs=(
                "set / network-instance default static-routes route 192.168.0.0/16 admin-state enable",
                "set / network-instance default static-routes route 192.168.0.0/16 next-hop-group spine",
            ),
            complaint="host2 and host3 can't reach host1.",
            answer="leaf1 has lost its static route for 192.168.0.0/16, so traffic reaches host1 but host1's replies die at leaf1.",
            clues=(("192.168.0.0/16", "no route", "missing", "route back", "return", "default route"),),
        ),
    ]
}

FABRIC = Lab(
    name="fabric",
    inventory=Path("lab/inventory.yml"),
    hosts=FABRIC_HOSTS,
    # Each host from its own leaf, and each host network from across the fabric, from the gateway address.
    probes=(
        ("leaf1", FABRIC_HOSTS["host1"], None),
        ("leaf2", FABRIC_HOSTS["host2"], None),
        ("leaf2", FABRIC_HOSTS["host3"], None),
        ("leaf1", FABRIC_HOSTS["host2"], "192.168.11.1"),
        ("leaf1", FABRIC_HOSTS["host3"], "192.168.11.1"),
        ("leaf2", FABRIC_HOSTS["host1"], "192.168.12.1"),
    ),
    faults=FABRIC_FAULTS,
    state=Path("lab/.gremlin.json"),
)

WAN_HOSTS = {
    "hq-user1": "10.10.10.11",
    "hq-user2": "10.10.10.12",
    "hq-srv1": "10.10.100.10",
    "ops-user1": "10.20.10.11",
    "ops-srv1": "10.20.100.10",
    "br-user1": "10.30.10.11",
}

BACKUP_IN_USE = "The 1G link between Ops and the branch, a backup, is carrying traffic, though the branch's 10G link to HQ is up."
LONG_WAY = "Traffic between HQ and Ops is going the long way, through the branch, though the 25G link between them is up."
HQ_SERVER_GONE = "Nobody can reach HQ's server, hq-srv1, from anywhere, not even from HQ's own users."
OPS_SERVER_GONE = "Nobody can reach Ops's server, ops-srv1, from anywhere, not even from Ops's own user."
HQ_SERVER_FROM_AFAR = "The branch and Ops can't reach HQ's server, hq-srv1, though HQ's own users can."
OPS_SERVER_FROM_AFAR = "HQ and the branch can't reach Ops's server, ops-srv1, though Ops's own user can."

# Two pairs share a complaint, so the model has to look rather than guess. Each cause says the other end of
# the link is as it should be, since a mismatch could be fixed at either end: the gremlin changed one, and
# it is the one that differs from every other interface in the lab.
WAN_FAULTS = {
    fault.name: fault
    for fault in [
        Fault(
            name="cost",
            device="hq-core",
            breaks=(f"set {OSPF} area 0.0.0.0 interface ethernet-1/20.0 metric 1000",),
            repairs=(f"delete {OSPF} area 0.0.0.0 interface ethernet-1/20.0 metric",),
            complaint=BACKUP_IN_USE,
            answer=(
                "hq-core's OSPF cost on ethernet-1/20.0, its 10G link to the branch, is 1000 where it should be 10, so "
                "HQ sends its traffic for the branch through Ops and the 1G link. The branch's costs are as they should be."
            ),
            clues=(("cost", "metric"), ("1000", "ethernet-1/20")),
            takes=5.0,
            where="hq-core:ethernet-1/20.0",
            effect="wan",
        ),
        Fault(
            name="area",
            device="branch",
            breaks=(
                f"delete {OSPF} area 0.0.0.0 interface ethernet-1/1.0",
                f"set {OSPF} area 0.0.0.3 interface ethernet-1/1.0 interface-type point-to-point",
            ),
            repairs=(
                f"delete {OSPF} area 0.0.0.3",
                f"set {OSPF} area 0.0.0.0 interface ethernet-1/1.0 interface-type point-to-point",
            ),
            complaint=BACKUP_IN_USE,
            answer=(
                "The branch's ethernet-1/1.0, its 10G link to HQ, is in OSPF area 0.0.0.3, and hq-core's end is in area "
                "0.0.0.0, so they aren't neighbors, and the branch's traffic to and from HQ goes through Ops and the 1G "
                "link. hq-core's end is as it should be."
            ),
            clues=(("area",),),
            takes=50.0,
            where="branch:ethernet-1/1.0",
            effect="wan",
        ),
        Fault(
            name="mtu",
            device="ops-core",
            breaks=("set / interface ethernet-1/1 subinterface 0 ip-mtu 1400",),
            repairs=("delete / interface ethernet-1/1 subinterface 0 ip-mtu",),
            complaint=LONG_WAY,
            answer=(
                "ops-core's ethernet-1/1.0, its 25G link to HQ, has an IP MTU of 1400, and hq-core's end 1500, so their "
                "OSPF adjacency sticks in exstart, and traffic between HQ and Ops goes around through the branch. "
                "hq-core's end is as it should be."
            ),
            clues=(("mtu",),),
            takes=20.0,
            where="ops-core:ethernet-1/1.0",
            effect="wan",
        ),
        Fault(
            name="passive",
            device="hq-core",
            breaks=(f"set {OSPF} area 0.0.0.1 interface ethernet-1/3.0 passive true",),
            repairs=(f"delete {OSPF} area 0.0.0.1 interface ethernet-1/3.0 passive",),
            complaint=HQ_SERVER_GONE,
            answer=(
                "hq-core's ethernet-1/3.0, its link to hq-dc, is passive in OSPF, so it sends no hellos and the two "
                "aren't neighbors: HQ's datacenter (area 0.0.0.1) is cut off, and nothing else has a route to "
                "10.10.100.0/24. hq-dc is as it should be."
            ),
            clues=(("passive",),),
            takes=50.0,
            where="hq-core:ethernet-1/3.0",
            effect="dc",
        ),
        Fault(
            name="hello",
            device="hq-dc",
            breaks=(f"set {OSPF} area 0.0.0.1 interface ethernet-1/1.0 hello-interval 5",),
            repairs=(f"delete {OSPF} area 0.0.0.1 interface ethernet-1/1.0 hello-interval",),
            complaint=HQ_SERVER_GONE,
            answer=(
                "hq-dc's ethernet-1/1.0, its link to hq-core, sends OSPF hellos every 5 seconds, and hq-core's end every "
                "10, so they aren't neighbors: HQ's datacenter (area 0.0.0.1) is cut off, and nothing else has a route "
                "to 10.10.100.0/24. hq-core is as it should be."
            ),
            clues=(("hello",),),
            # Each end drops the other when its dead interval (40 seconds) runs out with no matching hello. Live,
            # hq-dc had dropped hq-core by 45 seconds and hq-core hq-dc by 74.
            takes=75.0,
            where="hq-dc:ethernet-1/1.0",
            effect="dc",
        ),
        Fault(
            name="static",
            device="ops-core",
            breaks=(
                "set / network-instance default next-hop-groups group null admin-state enable",
                "set / network-instance default next-hop-groups group null blackhole generate-icmp false",
                "set / network-instance default static-routes route 10.30.10.0/24 admin-state enable",
                "set / network-instance default static-routes route 10.30.10.0/24 next-hop-group null",
            ),
            repairs=(
                "delete / network-instance default static-routes",
                "delete / network-instance default next-hop-groups",
            ),
            complaint="The branch's user can't reach anything at Ops, though everything at HQ works.",
            answer=(
                "ops-core has a static route for 10.30.10.0/24, the branch's LAN, that points at next-hop group null, a "
                "blackhole. A static route beats OSPF's, so ops-core discards everything for the branch's user, "
                "including Ops's replies."
            ),
            clues=(("static",), ("blackhole", "black hole", "null", "discard", "drop")),
            takes=10.0,
            where="ops-core:10.30.10.0/24",
        ),
        # Harder: every adjacency stays full, and only the routes say anything is wrong.
        Fault(
            name="summary",
            device="hq-core",
            breaks=(f"set {OSPF} area 0.0.0.1 area-range 10.10.0.0/16 advertise false",),
            repairs=(f"delete {OSPF} area 0.0.0.1 area-range 10.10.0.0/16",),
            complaint=HQ_SERVER_FROM_AFAR,
            answer=(
                "hq-core, the border router for HQ's datacenter area (0.0.0.1), has an area range 10.10.0.0/16 set not to "
                "advertise, so it keeps the datacenter's networks out of area 0, and the rest of the WAN has no route to "
                "10.10.100.0/24. Every adjacency is full, and hq-dc is as it should be."
            ),
            clues=(("range", "summar", "advertise"),),
            takes=15.0,
            where="hq-core:10.10.0.0/16",
        ),
        # Harder: an adjacency is missing, and the typed tools show no setting that differs; the cause is in the
        # configuration.
        Fault(
            name="stub",
            device="ops-dc",
            breaks=(f"set {OSPF} area 0.0.0.2 stub summaries true",),
            repairs=(f"delete {OSPF} area 0.0.0.2 stub",),
            complaint=OPS_SERVER_GONE,
            answer=(
                "ops-dc treats area 0.0.0.2 as a stub area and ops-core doesn't, so their hellos disagree (the E bit) and "
                "they aren't neighbors: Ops's datacenter is cut off, and nothing else has a route to 10.20.100.0/24. "
                "ops-core's area settings are as they should be."
            ),
            clues=(("stub",),),
            takes=75.0,
            where="ops-dc:0.0.0.2",
            effect="dc",
        ),
        Fault(
            name="auth",
            device="ops-core",
            breaks=(
                "set / system authentication keychain ospf-dc admin-state enable",
                "set / system authentication keychain ospf-dc type ospf",
                "set / system authentication keychain ospf-dc key 1 algorithm md5",
                'set / system authentication keychain ospf-dc key 1 authentication-key "lab-key-1"',
                f"set {OSPF} area 0.0.0.2 interface ethernet-1/3.0 authentication keychain ospf-dc",
            ),
            repairs=(
                f"delete {OSPF} area 0.0.0.2 interface ethernet-1/3.0 authentication",
                "delete / system authentication keychain ospf-dc",
            ),
            complaint=OPS_SERVER_GONE,
            answer=(
                "ops-core's ethernet-1/3.0, its link to ops-dc, uses OSPF authentication (MD5, keychain ospf-dc) and "
                "ops-dc's end uses none, so they aren't neighbors: Ops's datacenter is cut off, and nothing else has a "
                "route to 10.20.100.0/24. ops-dc is as it should be."
            ),
            clues=(("authenticat", "md5", "keychain"),),
            takes=75.0,
            where="ops-core:ethernet-1/3.0",
            effect="dc",
        ),
    ]
}

# Variants: each WAN fault anywhere it fits. A fault that kills an adjacency can go on either end of any of the
# five, and its complaint is whatever losing that adjacency looks like to users.


@dataclass(frozen=True)
class LinkEnd:
    """One end of an OSPF adjacency: the router, the subinterface OSPF runs on, and what the link leads to."""

    device: str
    interface: str
    to: str


@dataclass(frozen=True)
class Adjacency:
    """One of the WAN's OSPF adjacencies, and what users notice when it is gone."""

    ends: tuple[LinkEnd, LinkEnd]
    area: str
    # An area no router has, for the area fault: the backbone's links go to 0.0.0.3, and a datacenter's to the other
    # datacenter's area, as if its configuration had been copied.
    wrong_area: str
    speed: str
    complaint: str
    # What follows from losing it, after "so they aren't neighbors: ".
    consequence: str
    effect: str


FAILOVER = (
    "In last night's failover test, with its 10G link to HQ shut, the branch lost touch with everything, though its 1G "
    "backup link to Ops was up. The 10G link is back, and everything works again."
)

WAN_ADJACENCIES = (
    Adjacency(
        ends=(LinkEnd("hq-core", "ethernet-1/1.0", "Ops"), LinkEnd("ops-core", "ethernet-1/1.0", "HQ")),
        area="0.0.0.0", wrong_area="0.0.0.3", speed="25G", complaint=LONG_WAY,
        consequence="traffic between HQ and Ops goes around through the branch", effect="wan",
    ),
    Adjacency(
        ends=(LinkEnd("hq-core", "ethernet-1/20.0", "the branch"), LinkEnd("branch", "ethernet-1/1.0", "HQ")),
        area="0.0.0.0", wrong_area="0.0.0.3", speed="10G", complaint=BACKUP_IN_USE,
        consequence="the branch's traffic to and from HQ goes through Ops and the 1G link", effect="wan",
    ),
    Adjacency(
        ends=(LinkEnd("ops-core", "ethernet-1/20.0", "the branch"), LinkEnd("branch", "ethernet-1/2.0", "Ops")),
        area="0.0.0.0", wrong_area="0.0.0.3", speed="1G", complaint=FAILOVER,
        consequence="the 1G backup link carries nothing, so with its 10G link to HQ down, the branch is cut off",
        effect="wan",
    ),
    Adjacency(
        ends=(LinkEnd("hq-core", "ethernet-1/3.0", "hq-dc"), LinkEnd("hq-dc", "ethernet-1/1.0", "hq-core")),
        area="0.0.0.1", wrong_area="0.0.0.2", speed="", complaint=HQ_SERVER_GONE,
        consequence="HQ's datacenter (area 0.0.0.1) is cut off, and nothing else has a route to 10.10.100.0/24",
        effect="dc",
    ),
    Adjacency(
        ends=(LinkEnd("ops-core", "ethernet-1/3.0", "ops-dc"), LinkEnd("ops-dc", "ethernet-1/1.0", "ops-core")),
        area="0.0.0.2", wrong_area="0.0.0.1", speed="", complaint=OPS_SERVER_GONE,
        consequence="Ops's datacenter (area 0.0.0.2) is cut off, and nothing else has a route to 10.20.100.0/24",
        effect="dc",
    ),
)

KEYCHAIN = (
    "set / system authentication keychain {chain} admin-state enable",
    "set / system authentication keychain {chain} type ospf",
    "set / system authentication keychain {chain} key 1 algorithm md5",
    'set / system authentication keychain {chain} key 1 authentication-key "lab-key-1"',
)


def adjacency_faults(adjacency: Adjacency, end: LinkEnd, peer: LinkEnd) -> list[Fault]:
    """The faults that keep two routers from being neighbors, made at one end of their adjacency."""
    area, interface = adjacency.area, end.interface
    port, subinterface = interface.rsplit(".", 1)
    link = f"its {adjacency.speed} link to {end.to}" if adjacency.speed else f"its link to {end.to}"
    at = f"{end.device}'s {interface}, {link},"
    lost = adjacency.consequence
    chain = "ospf-wan" if adjacency.effect == "wan" else "ospf-dc"
    common = dict(device=end.device, complaint=adjacency.complaint, where=f"{end.device}:{interface}", effect=adjacency.effect)
    return [
        Fault(
            name="passive",
            breaks=(f"set {OSPF} area {area} interface {interface} passive true",),
            repairs=(f"delete {OSPF} area {area} interface {interface} passive",),
            answer=(
                f"{at} is passive in OSPF, so it sends no hellos and the two aren't neighbors: {lost}. "
                f"{peer.device} is as it should be."
            ),
            clues=(("passive",),),
            takes=50.0,
            **common,
        ),
        Fault(
            name="hello",
            breaks=(f"set {OSPF} area {area} interface {interface} hello-interval 5",),
            repairs=(f"delete {OSPF} area {area} interface {interface} hello-interval",),
            answer=(
                f"{at} sends OSPF hellos every 5 seconds, and {peer.device}'s end every 10, so they aren't neighbors: "
                f"{lost}. {peer.device} is as it should be."
            ),
            clues=(("hello",),),
            takes=75.0,
            **common,
        ),
        Fault(
            name="area",
            breaks=(
                f"delete {OSPF} area {area} interface {interface}",
                f"set {OSPF} area {adjacency.wrong_area} interface {interface} interface-type point-to-point",
            ),
            repairs=(
                f"delete {OSPF} area {adjacency.wrong_area}",
                f"set {OSPF} area {area} interface {interface} interface-type point-to-point",
            ),
            answer=(
                f"{at} is in OSPF area {adjacency.wrong_area}, and {peer.device}'s end is in area {area}, so they aren't "
                f"neighbors: {lost}. {peer.device}'s end is as it should be."
            ),
            clues=(("area",),),
            takes=50.0,
            **common,
        ),
        Fault(
            name="mtu",
            breaks=(f"set / interface {port} subinterface {subinterface} ip-mtu 1400",),
            repairs=(f"delete / interface {port} subinterface {subinterface} ip-mtu",),
            answer=(
                f"{at} has an IP MTU of 1400, and {peer.device}'s end 1500, so their OSPF adjacency sticks in exstart: "
                f"{lost}. {peer.device}'s end is as it should be."
            ),
            clues=(("mtu",),),
            takes=20.0,
            **common,
        ),
        Fault(
            name="auth",
            breaks=(
                *(command.format(chain=chain) for command in KEYCHAIN),
                f"set {OSPF} area {area} interface {interface} authentication keychain {chain}",
            ),
            repairs=(
                f"delete {OSPF} area {area} interface {interface} authentication",
                f"delete / system authentication keychain {chain}",
            ),
            answer=(
                f"{at} uses OSPF authentication (MD5, keychain {chain}) and {peer.device}'s end uses none, so they aren't "
                f"neighbors: {lost}. {peer.device} is as it should be."
            ),
            clues=(("authenticat", "md5", "keychain"),),
            takes=75.0,
            **common,
        ),
    ]


def stub_fault(adjacency: Adjacency, end: LinkEnd, peer: LinkEnd) -> Fault:
    """A datacenter's area made a stub at one router only."""
    area = adjacency.area
    return Fault(
        name="stub",
        device=end.device,
        breaks=(f"set {OSPF} area {area} stub summaries true",),
        repairs=(f"delete {OSPF} area {area} stub",),
        complaint=adjacency.complaint,
        answer=(
            f"{end.device} treats area {area} as a stub area and {peer.device} doesn't, so their hellos disagree (the E "
            f"bit) and they aren't neighbors: {adjacency.consequence}. {peer.device}'s area settings are as they should be."
        ),
        clues=(("stub",),),
        takes=75.0,
        where=f"{end.device}:{area}",
        effect="dc",
    )


def cost_fault(device: str, interface: str, metric: int, usual: int, link: str, complaint: str, result: str, peer: str) -> Fault:
    """An OSPF cost that moves traffic: raised on a link it should take, or lowered on the backup."""
    port = interface.rsplit(".", 1)[0]
    return Fault(
        name="cost",
        device=device,
        breaks=(f"set {OSPF} area 0.0.0.0 interface {interface} metric {metric}",),
        repairs=(f"delete {OSPF} area 0.0.0.0 interface {interface} metric",),
        complaint=complaint,
        answer=(
            f"{device}'s OSPF cost on {interface}, {link}, is {metric} where it should be {usual}, so {result}. "
            f"{peer}'s costs are as they should be."
        ),
        clues=(("cost", "metric"), (port,)),
        takes=5.0,
        where=f"{device}:{interface}",
        effect="wan",
    )


def static_fault(device: str, prefix: str, network: str, complaint: str, discards: str) -> Fault:
    """A static route to a blackhole, for a network OSPF should reach."""
    return Fault(
        name="static",
        device=device,
        breaks=(
            "set / network-instance default next-hop-groups group null admin-state enable",
            "set / network-instance default next-hop-groups group null blackhole generate-icmp false",
            f"set / network-instance default static-routes route {prefix} admin-state enable",
            f"set / network-instance default static-routes route {prefix} next-hop-group null",
        ),
        repairs=("delete / network-instance default static-routes", "delete / network-instance default next-hop-groups"),
        complaint=complaint,
        answer=(
            f"{device} has a static route for {prefix}, {network}, that points at next-hop group null, a blackhole. A "
            f"static route beats OSPF's, so {device} discards {discards}."
        ),
        clues=(("static",), ("blackhole", "black hole", "null", "discard", "drop")),
        takes=10.0,
        where=f"{device}:{prefix}",
    )


def summary_fault(device: str, area: str, prefix: str, complaint: str, kept: str, server: str, peer: str) -> Fault:
    """A datacenter's networks kept out of the backbone by its border router's area range."""
    return Fault(
        name="summary",
        device=device,
        breaks=(f"set {OSPF} area {area} area-range {prefix} advertise false",),
        repairs=(f"delete {OSPF} area {area} area-range {prefix}",),
        complaint=complaint,
        answer=(
            f"{device}, the border router for {kept} area ({area}), has an area range {prefix} set not to advertise, so "
            f"it keeps {server} out of area 0, and the rest of the WAN has no route to it. Every adjacency is full, and "
            f"{peer} is as it should be."
        ),
        clues=(("range", "summar", "advertise"),),
        takes=15.0,
        where=f"{device}:{prefix}",
    )


SERVERS_APART = "The two servers, hq-srv1 and ops-srv1, can't reach each other, though everyone else reaches both."

# A cable that loses packets: netem on one end's port, beneath SR Linux, which counts them sent while the far end
# never counts them arriving. Nothing is down and no setting differs, so only the counters at both ends tell.
LOSS_PERCENT = 5
BREAKS_UP = "the sound keeps breaking up."
HQ_SERVER_PINGS = (
    "About one ping in twenty from the users to HQ's server, hq-srv1, goes unanswered, from every site. Pings to Ops's "
    "server, and among the users, all answer, and nothing is down."
)
OPS_SERVER_PINGS = (
    "About one ping in twenty from the users to Ops's server, ops-srv1, goes unanswered, from every site. Pings to HQ's "
    "server, and among the users, all answer, and nothing is down."
)


@dataclass(frozen=True)
class LossyCable:
    """One direction of a cable the gremlin can make lose packets, and what users notice."""

    sender: str
    port: str
    receiver: str
    far_port: str
    # The cable, as the cause names it: "the branch's 10G link to HQ".
    cable: str
    complaint: str
    # What it carries in this direction, after "so it loses ".
    carries: str


LOSSY_CABLES = (
    LossyCable(
        "branch", "ethernet-1/1", "hq-core", "ethernet-1/20", "the branch's 10G link to HQ",
        f"On calls, people at HQ and Ops can't make out what the branch's user says: {BREAKS_UP} The branch's user hears "
        "them clearly, and nothing is down.",
        "part of everything the branch sends HQ and Ops, which goes through HQ",
    ),
    LossyCable(
        "hq-core", "ethernet-1/20", "branch", "ethernet-1/1", "HQ's 10G link to the branch",
        f"On calls, the branch's user can't make out what people at HQ and Ops say: {BREAKS_UP} They hear the branch's "
        "user clearly, and nothing is down.",
        "part of everything HQ and Ops send the branch, which goes through HQ",
    ),
    LossyCable(
        "hq-core", "ethernet-1/1", "ops-core", "ethernet-1/1", "HQ's 25G link to Ops",
        f"On calls, Ops's user can't make out what people at HQ and the branch say: {BREAKS_UP} They hear Ops's user "
        "clearly, and nothing is down.",
        "part of everything HQ and the branch send Ops",
    ),
    LossyCable(
        "ops-core", "ethernet-1/1", "hq-core", "ethernet-1/1", "Ops's 25G link to HQ",
        f"On calls, people at HQ and the branch can't make out what Ops's user says: {BREAKS_UP} Ops's user hears them "
        "clearly, and nothing is down.",
        "part of everything Ops sends HQ and the branch",
    ),
    LossyCable(
        "hq-core", "ethernet-1/10", "hq-sw1", "ethernet-1/1", "HQ's link to its users' switch, hq-sw1",
        f"On calls, HQ's users can't make out what people at Ops and the branch say: {BREAKS_UP} They hear HQ's users "
        "clearly, HQ's two users hear each other clearly, and nothing is down.",
        "part of everything sent to HQ's users from beyond their switch",
    ),
    LossyCable(
        "hq-sw1", "ethernet-1/1", "hq-core", "ethernet-1/10", "hq-sw1's link to hq-core",
        f"On calls, people at Ops and the branch can't make out what HQ's users say: {BREAKS_UP} HQ's users hear them "
        "and each other clearly, and nothing is down.",
        "part of everything HQ's users send beyond their switch",
    ),
    LossyCable(
        "hq-core", "ethernet-1/3", "hq-dc", "ethernet-1/1", "hq-core's link to HQ's datacenter router, hq-dc",
        HQ_SERVER_PINGS, "part of everything sent to HQ's server, hq-srv1",
    ),
    LossyCable(
        "hq-dc", "ethernet-1/1", "hq-core", "ethernet-1/3", "hq-dc's link to hq-core",
        HQ_SERVER_PINGS, "part of everything HQ's server, hq-srv1, sends",
    ),
    LossyCable(
        "ops-core", "ethernet-1/3", "ops-dc", "ethernet-1/1", "ops-core's link to Ops's datacenter router, ops-dc",
        OPS_SERVER_PINGS, "part of everything sent to Ops's server, ops-srv1",
    ),
    LossyCable(
        "ops-dc", "ethernet-1/1", "ops-core", "ethernet-1/3", "ops-dc's link to ops-core",
        OPS_SERVER_PINGS, "part of everything Ops's server, ops-srv1, sends",
    ),
)


def linux_name(port: str) -> str:
    """The Linux interface beneath an SR Linux port in containerlab: ethernet-1/20 is e1-20."""
    return "e" + port.removeprefix("ethernet-").replace("/", "-")


def loss_fault(cable: LossyCable, name: str = "loss") -> Fault:
    """A cable that loses some of what one end sends, made with netem on that end's port."""
    device = linux_name(cable.port)
    return Fault(
        name=name,
        device=cable.sender,
        breaks=(),
        repairs=(),
        container_breaks=(f"tc qdisc add dev {device} root netem loss {LOSS_PERCENT}%",),
        container_repairs=(f"tc qdisc del dev {device} root",),
        complaint=cable.complaint,
        answer=(
            f"The cable from {cable.sender}'s {cable.port} to {cable.receiver}'s {cable.far_port} ({cable.cable}) loses "
            f"about {LOSS_PERCENT}% of the packets {cable.sender} sends on it: {cable.sender} counts them sent, and "
            f"{cable.receiver} never counts them arriving, as errors or otherwise, so it loses {cable.carries}. What "
            f"{cable.receiver} sends the other way all arrives. Neither device's configuration is at fault: the cable or "
            "circuit is, or an optic at either end."
        ),
        clues=(("lost", "loss", "losing", "drop"), (cable.receiver,)),
        where=f"{cable.sender}:{cable.port}",
        link=(cable.sender, cable.receiver),
        polled=True,
        evidence=(
            Evidence(
                f"Going on: {cable.receiver} counts fewer packets arriving than {cable.sender} sends it on the cable",
                "list_devices",
                ("^Going on", re.escape(
                    f"{cable.receiver}:{cable.far_port} counted fewer packets arriving than {cable.sender}:{cable.port} sent"
                )),
                part="events",
            ),
        ),
    )




def wan_variants() -> dict[str, tuple[Fault, ...]]:
    """Every place each WAN fault can go, its usual place (WAN_FAULTS) first."""
    found: dict[str, list[Fault]] = {}
    for adjacency in WAN_ADJACENCIES:
        for end, peer in (adjacency.ends, adjacency.ends[::-1]):
            for fault in adjacency_faults(adjacency, end, peer):
                found.setdefault(fault.name, []).append(fault)
            if adjacency.effect == "dc":
                found.setdefault("stub", []).append(stub_fault(adjacency, end, peer))
    found["cost"] = [
        cost_fault("branch", "ethernet-1/1.0", 1000, 10, "its 10G link to HQ", BACKUP_IN_USE,
                   "the branch sends its traffic for HQ, and for Ops, over the 1G link", "hq-core"),
        cost_fault("hq-core", "ethernet-1/1.0", 1000, 4, "its 25G link to Ops",
                   "Traffic from HQ to Ops is going the long way, through the branch, though the 25G link between them is up.",
                   "HQ sends its traffic for Ops through the branch", "ops-core"),
        cost_fault("ops-core", "ethernet-1/1.0", 1000, 4, "its 25G link to HQ",
                   "Traffic from Ops to HQ is going the long way, through the branch, though the 25G link between them is up.",
                   "Ops sends its traffic for HQ through the branch", "hq-core"),
        cost_fault("ops-core", "ethernet-1/20.0", 1, 100, "its 1G link to the branch", BACKUP_IN_USE,
                   "Ops sends its traffic for the branch over the 1G link instead of through HQ", "branch"),
        cost_fault("branch", "ethernet-1/2.0", 1, 100, "its 1G link to Ops", BACKUP_IN_USE,
                   "the branch sends its traffic for Ops, and for HQ, over the 1G link", "ops-core"),
    ]
    found["static"] = [
        static_fault("hq-core", "10.30.10.0/24", "the branch's LAN", "The branch's user can't reach anything at HQ or Ops.",
                     "everything for the branch's user, including the replies from HQ, and from Ops, which go through HQ"),
        static_fault("hq-core", "10.20.100.0/24", "Ops's datacenter LAN", OPS_SERVER_FROM_AFAR,
                     "everything for Ops's server from HQ, and from the branch, whose traffic for Ops goes through HQ"),
        static_fault("ops-core", "10.10.100.0/24", "HQ's datacenter LAN",
                     "Nobody at Ops can reach HQ's server, hq-srv1, though HQ's users and the branch can.",
                     "everything Ops sends HQ's server"),
        static_fault("branch", "10.10.100.0/24", "HQ's datacenter LAN",
                     "The branch's user can't reach HQ's server, hq-srv1, though everything else answers.",
                     "everything the branch's user sends HQ's server"),
        static_fault("branch", "10.20.100.0/24", "Ops's datacenter LAN",
                     "The branch's user can't reach Ops's server, ops-srv1, though everything else answers.",
                     "everything the branch's user sends Ops's server"),
        static_fault("hq-dc", "10.20.100.0/24", "Ops's datacenter LAN", SERVERS_APART,
                     "everything HQ's server sends Ops's server, replies included"),
        static_fault("ops-dc", "10.10.100.0/24", "HQ's datacenter LAN", SERVERS_APART,
                     "everything Ops's server sends HQ's server, replies included"),
    ]
    found["summary"] = [
        summary_fault("hq-core", "0.0.0.1", "10.10.100.0/24", HQ_SERVER_FROM_AFAR, "HQ's datacenter",
                      "HQ's server network, 10.10.100.0/24,", "hq-dc"),
        summary_fault("ops-core", "0.0.0.2", "10.20.0.0/16", OPS_SERVER_FROM_AFAR, "Ops's datacenter",
                      "the datacenter's networks, 10.20.100.0/24 among them,", "ops-dc"),
        summary_fault("ops-core", "0.0.0.2", "10.20.100.0/24", OPS_SERVER_FROM_AFAR, "Ops's datacenter",
                      "Ops's server network, 10.20.100.0/24,", "ops-dc"),
    ]
    found["loss"] = [loss_fault(cable) for cable in LOSSY_CABLES]
    variants = {}
    for name, usual in WAN_FAULTS.items():
        others = [fault for fault in found[name] if fault.key != usual.key]
        variants[name] = (usual, *others)
    return variants


# The usual place for a lossy cable: the branch's 10G link to HQ, from the branch.
WAN_FAULTS["loss"] = loss_fault(LOSSY_CABLES[0])

WAN = Lab(
    name="wan",
    inventory=Path("lab/wan/inventory.yml"),
    hosts=WAN_HOSTS,
    # Each host from its own router, and the servers and the branch from across the WAN, from the gateway address.
    probes=(
        ("hq-core", WAN_HOSTS["hq-user1"], None),
        ("hq-core", WAN_HOSTS["hq-user2"], None),
        ("hq-dc", WAN_HOSTS["hq-srv1"], None),
        ("ops-core", WAN_HOSTS["ops-user1"], None),
        ("ops-dc", WAN_HOSTS["ops-srv1"], None),
        ("branch", WAN_HOSTS["br-user1"], None),
        ("branch", WAN_HOSTS["hq-srv1"], "10.30.10.1"),
        ("branch", WAN_HOSTS["ops-srv1"], "10.30.10.1"),
        ("ops-core", WAN_HOSTS["hq-srv1"], "10.20.10.1"),
        ("hq-dc", WAN_HOSTS["ops-srv1"], "10.10.100.1"),
        ("ops-dc", WAN_HOSTS["br-user1"], "10.20.100.1"),
    ),
    faults=WAN_FAULTS,
    state=Path("lab/wan/.gremlin.json"),
    adjacencies={"hq-core": 3, "hq-dc": 1, "branch": 2, "ops-core": 3, "ops-dc": 1},
    tries=3,
    # Each pair touches separate parts of the WAN, so both sets of symptoms show and neither complaint denies
    # the other: in its usual places, and anywhere (see Lab.pairs).
    pairs=(("mtu", "hello"), ("area", "passive"), ("cost", "auth"), ("hello", "stub")),
    variants=wan_variants(),
    containers="clab-wan-",
)

ENTERPRISE_HOSTS = {
    "hq-user1": "10.10.110.11",
    "hq-user2": "10.10.110.12",
    "hq-user3": "10.10.110.13",
    "hq-phone1": "10.10.120.11",
    "hq-phone2": "10.10.120.12",
    "dc-app1": "10.50.10.11",
    "dc-app2": "10.50.10.12",
    "dc-db1": "10.50.20.11",
    "br1-user1": "10.21.10.11",
    "br2-user1": "10.22.10.11",
    "br3-user1": "10.23.10.11",
    "inet-srv1": "198.51.100.140",
    "inet-srv2": "203.0.113.140",
}


def cut_off(user: str, branch: str) -> str:
    """The complaint when a branch can reach nothing beyond itself, and nothing beyond it can reach the branch."""
    return (
        f"{user}, at the {branch} branch, can't reach anything outside the branch: not HQ, the datacenter, the other "
        f"branches, or the internet. Nobody outside the branch can reach {user} either. Everyone else reaches everything."
    )


# The enterprise lab's faults are on its SR Linux devices only: the branches, the access switches, and the
# datacenter's fabric. Three cut a branch off, each its own way, so the model has to look rather than guess.
ENTERPRISE_FAULTS = {
    fault.name: fault
    for fault in [
        Fault(
            name="peeras",
            device="br2",
            breaks=("set / network-instance default protocols bgp group carrier-a peer-as 64501",),
            repairs=("set / network-instance default protocols bgp group carrier-a peer-as 64500",),
            complaint=cut_off("br2-user1", "br2"),
            answer=(
                "br2's BGP group carrier-a, for its one session, to carrier-a (100.64.1.4), has peer AS 64501, "
                "carrier-b's AS, where carrier-a is AS 64500. So br2 refuses carrier-a's OPEN message (Bad Peer AS), "
                "the session never comes up, and br2 neither learns routes nor announces its own: its users' network, "
                "10.22.10.0/24, is cut off from everything beyond the branch. carrier-a is as it should be: its sessions "
                "to wan1 and br1 are up."
            ),
            clues=(("peer as", "peer-as", "64501", "bad peer", "as number", "autonomous system"),),
            takes=10.0,
            evidence=(
                Evidence(
                    "br2's session to carrier-a isn't up, and br2 refused carrier-a's OPEN for its AS",
                    "bgp_sessions",
                    ('"device":"br2"', '"peer_address":"100.64.1.4"', '"state":"(?!Established)', r"Bad Peer As\), sent"),
                    part="items",
                ),
                Evidence(
                    "br2 has carrier-a's AS as 64501",
                    "bgp_sessions",
                    ('"device":"br2"', '"peer_address":"100.64.1.4"', r'"peer_as":64501\b'),
                    part="items",
                ),
                Evidence(
                    "What changed: br2's own configured peer AS for carrier-a, from 64500 to 64501",
                    "bgp_sessions",
                    ("^.*br2's BGP session with 100.64.1.4 changed", r"peer_as \(configured on br2\) from 64500 to 64501"),
                    part="changes",
                ),
                Evidence(
                    "Going on: br2's session to carrier-a went down",
                    "list_devices",
                    ("^Going on", "br2's BGP session with 100.64.1.4 was established, then"),
                    part="events",
                ),
            ),
        ),
        Fault(
            name="shut",
            device="br3",
            breaks=("set / network-instance default protocols bgp neighbor 100.64.2.4 admin-state disable",),
            repairs=("delete / network-instance default protocols bgp neighbor 100.64.2.4 admin-state",),
            complaint=cut_off("br3-user1", "br3"),
            answer=(
                "br3's BGP session to carrier-b (100.64.2.4), its only way out, is administratively disabled on br3 "
                "(admin-state disable), so br3 doesn't try to open it: br3 neither learns routes nor announces its own, "
                "and its users' network, 10.23.10.0/24, is cut off from everything beyond the branch. carrier-b is as it "
                "should be: its sessions to wan2 and br1 are up."
            ),
            clues=(("admin", "disabled", "shut"),),
            takes=10.0,
            evidence=(
                Evidence(
                    "br3's session to carrier-b isn't up, and br3 has it disabled",
                    "bgp_sessions",
                    ('"device":"br3"', '"peer_address":"100.64.2.4"', '"state":"(?!Established)', '"admin-state disable"'),
                    part="items",
                ),
                Evidence(
                    "What changed: br3's session to carrier-b was disabled",
                    "bgp_sessions",
                    ("^.*br3's BGP session with 100.64.2.4 changed", "admin-state disable"),
                    part="changes",
                ),
                Evidence(
                    "Going on: br3's session to carrier-b went down",
                    "list_devices",
                    ("^Going on", "br3's BGP session with 100.64.2.4 was established, then"),
                    part="events",
                ),
            ),
        ),
        Fault(
            name="prefix",
            device="br1",
            breaks=(
                "delete / routing-policy prefix-set br1 prefix 10.21.10.0/24 mask-length-range exact",
                "set / routing-policy prefix-set br1 prefix 10.21.100.0/24 mask-length-range exact",
            ),
            repairs=(
                "delete / routing-policy prefix-set br1 prefix 10.21.100.0/24 mask-length-range exact",
                "set / routing-policy prefix-set br1 prefix 10.21.10.0/24 mask-length-range exact",
            ),
            complaint=cut_off("br1-user1", "br1"),
            answer=(
                "br1's prefix-set br1, which its export policy own-prefixes matches toward both carriers, lists "
                "10.21.100.0/24 where its users' network, 10.21.10.0/24, belongs: a typo. So br1 announces only its "
                "loopback, 10.255.2.1/32, and nothing beyond the branch has a route to br1's users: br1-user1's packets "
                "get out, but the replies never find their way back. Both of br1's BGP sessions are up, and the "
                "carriers, WAN routers, and cores are as they should be."
            ),
            clues=(("prefix", "policy", "export", "announc", "advertis", "10.21.100"),),
            takes=10.0,
            evidence=(
                Evidence(
                    "What changed: wan1's route to br1's users went",
                    "routes",
                    ("^.*wan1's bgp route to 10.21.10.0/24", "is gone"),
                    arguments={"destination": ["10.21.10.11"]},
                    part="changes",
                ),
                Evidence(
                    "br1 sends carrier-a one route, where it sent two",
                    "bgp_sessions",
                    ('"device":"br1"', '"peer_address":"100.64.1.2"', '"state":"Established"', r'"sent_prefixes":1\b'),
                    part="items",
                ),
                Evidence(
                    "What changed: br1 sends its carriers fewer routes",
                    "bgp_sessions",
                    ("^.*br1's BGP session with 100.64.1.2 changed", "sent_prefixes from 2 to 1"),
                    part="changes",
                ),
                Evidence(
                    "br1's prefix-set names 10.21.100.0/24 where its users' network belongs",
                    "show",
                    (r"^\s*prefix 10\.21\.100\.0/24 ",),
                    arguments={"device": "br1", "command": "info from running routing-policy prefix-set br1"},
                ),
            ),
        ),
        Fault(
            name="vlan",
            device="hq-acc2",
            breaks=(
                "delete / network-instance vlan110 interface ethernet-1/1.0",
                "set / network-instance vlan120 interface ethernet-1/1.0",
            ),
            repairs=(
                "delete / network-instance vlan120 interface ethernet-1/1.0",
                "set / network-instance vlan110 interface ethernet-1/1.0",
            ),
            complaint=(
                "hq-user2, at HQ, can't reach anything, not even hq-user1 and hq-user3, who are on the same network at "
                "HQ. Everyone else, HQ's phones included, reaches everything."
            ),
            answer=(
                "On hq-acc2, ethernet-1/1, the port to hq-user2, is in the voice VLAN's mac-vrf, vlan120, where it "
                "belongs in the users' mac-vrf, vlan110, as the user ports on the other access switches are. So "
                "hq-user2 (10.10.110.12) is bridged onto the voice network, apart from its own network and its gateway, "
                "10.10.110.1. The cores and the other access switches are as they should be."
            ),
            clues=(("vlan120", "vlan 120", "voice"),),
            takes=10.0,
            evidence=(
                Evidence(
                    "hq-acc2's port to hq-user2 is in vlan120, where the other access switches' are in vlan110",
                    "interfaces",
                    ('"device":"hq-acc2"', '"name":"ethernet-1/1.0"', '"network_instance":"vlan120"'),
                    arguments={"devices": ["hq-acc1", "hq-acc2", "hq-acc3"]},
                    part="items",
                ),
                Evidence(
                    "What changed: hq-acc2's port to hq-user2 moved from vlan110 to vlan120",
                    "interfaces",
                    ("^.*hq-acc2's interface ethernet-1/1.0 changed", "network_instance from vlan110 to vlan120"),
                    arguments={"devices": ["hq-acc1", "hq-acc2", "hq-acc3"]},
                    part="changes",
                ),
            ),
        ),
    ]
}

# The fabric spreads its flows over both spines, so a lossy cable in it loses only the flows hashed onto it. Broken
# live, the flows between HQ and dc-db1 crossed this one (about 5% lost each way, in two runs of 200 pings a pair),
# and the branches' flows to dc-db1 crossed dc-spine2.
ENTERPRISE_FAULTS["lossy"] = loss_fault(
    LossyCable(
        "dc-spine1", "ethernet-1/1", "dc-leaf1", "ethernet-1/49", "dc-spine1's link to dc-leaf1",
        "About one ping in twenty between HQ and the datacenter's database server, dc-db1, goes unanswered, whether HQ's "
        "users and phones ping dc-db1 or dc-db1 pings them. Pings between dc-db1 and the branches all answer, and so do "
        "pings from HQ to the other servers and among HQ's own hosts. Nothing is down.",
        "part of what reaches dc-leaf1's servers through dc-spine1, which is the way HQ's traffic to dc-db1 goes",
    ),
    name="lossy",
)

ENTERPRISE = Lab(
    name="enterprise",
    inventory=Path("lab/enterprise/inventory.yml"),
    hosts=ENTERPRISE_HOSTS,
    # The datacenter's servers from their leaves, in the prod VRF, and each branch's user from its router. HQ's
    # access switches only bridge, and its cores are Junos, so HQ's hosts are pinged from the branches, and so
    # are the datacenter, the other branches, and the internet, from each branch's gateway address. Both leaves
    # own the servers' gateway address, so a server's reply goes to whichever leaf it sends on: dc-app1's bond
    # sends to dc-leaf2, and dc-leaf1 never hears its replies.
    probes=(
        Probe("dc-leaf2", ENTERPRISE_HOSTS["dc-app1"], network_instance="prod"),
        Probe("dc-leaf1", ENTERPRISE_HOSTS["dc-db1"], network_instance="prod"),
        Probe("dc-leaf2", ENTERPRISE_HOSTS["dc-app2"], network_instance="prod"),
        Probe("br1", ENTERPRISE_HOSTS["br1-user1"]),
        Probe("br2", ENTERPRISE_HOSTS["br2-user1"]),
        Probe("br3", ENTERPRISE_HOSTS["br3-user1"]),
        Probe("br1", ENTERPRISE_HOSTS["hq-user1"], "10.21.10.1"),
        Probe("br2", ENTERPRISE_HOSTS["hq-user2"], "10.22.10.1"),
        Probe("br3", ENTERPRISE_HOSTS["hq-user3"], "10.23.10.1"),
        Probe("br1", ENTERPRISE_HOSTS["hq-phone1"], "10.21.10.1"),
        Probe("br2", ENTERPRISE_HOSTS["hq-phone2"], "10.22.10.1"),
        Probe("br1", ENTERPRISE_HOSTS["dc-app1"], "10.21.10.1"),
        Probe("br2", ENTERPRISE_HOSTS["dc-db1"], "10.22.10.1"),
        Probe("br3", ENTERPRISE_HOSTS["dc-app2"], "10.23.10.1"),
        Probe("br2", ENTERPRISE_HOSTS["br3-user1"], "10.22.10.1"),
        Probe("br1", ENTERPRISE_HOSTS["inet-srv1"], "10.21.10.1"),
        Probe("br3", ENTERPRISE_HOSTS["inet-srv2"], "10.23.10.1"),
    ),
    faults=ENTERPRISE_FAULTS,
    state=Path("lab/enterprise/.gremlin.json"),
    adjacencies={"hq-core1": 5, "hq-core2": 5, "wan1": 2, "wan2": 2},
    sessions={
        "hq-core1": 7, "hq-core2": 7, "wan1": 3, "wan2": 3, "br1": 2, "br2": 1, "br3": 1, "dc-border1": 6,
        "dc-border2": 6, "dc-spine1": 8, "dc-spine2": 8, "dc-leaf1": 4, "dc-leaf2": 4,
    },
    tries=3,
    settles=120.0,
    containers="clab-enterprise-",
    outside=("edge1", "edge2", "isp-a", "isp-b", "carrier-a", "carrier-b"),
)

LABS = {lab.name: lab for lab in (FABRIC, WAN, ENTERPRISE)}
# Every fault, by name, whichever lab it is in. The names don't repeat across labs.
FAULTS = {name: fault for lab in LABS.values() for name, fault in lab.faults.items()}
LAB_OF = {name: lab for lab in LABS.values() for name in lab.faults}
# Every variant, by key (passive@hq-dc:ethernet-1/1.0), the usual places included, and every fault with a place.
VARIANTS = {
    fault.key: fault
    for lab in LABS.values()
    for fault in [*lab.faults.values(), *(variant for variants in lab.variants.values() for variant in variants)]
}


def blameable(lab: Lab) -> set[str]:
    """Every device a diagnosis in a lab may blame: the inventory's, the routers outside it, and each fault's."""
    faults = [*lab.faults.values(), *(variant for variants in lab.variants.values() for variant in variants)]
    named = {device.name for device in Inventory.load(lab.inventory).devices} | set(lab.outside)
    return named | {fault.device for fault in faults} | {end for fault in faults for end in fault.link or ()}


def fault_named(name: str) -> Fault:
    """A fault by name, in its usual place, or a variant by key."""
    if name in VARIANTS:
        return VARIANTS[name]
    if name in FAULTS:
        return FAULTS[name]
    raise GremlinError(f"No fault is called {name}. The faults are {', '.join(FAULTS)}, and a variant is fault@place.")


def label(fault: Fault) -> str:
    return fault.key if fault.where else f"{fault.name} on {fault.device}"


def anywhere_pair(lab: Lab, names: list[str]) -> list[Fault]:
    """
    Two faults in random places that leave each other's symptoms alone: the first
    where it changes the paths between sites, and the second where it cuts a
    datacenter off, on another device.
    """
    if len(names) != 2:
        raise GremlinError(f"Anywhere, the gremlin breaks one fault or a pair, not {len(names)}.")
    first, second = (lab.variants.get(name, ()) for name in names)
    choices = [
        [one, other]
        for one in first if one.effect == "wan"
        for other in second if other.effect == "dc" and other.device != one.device
    ]
    if not choices:
        raise GremlinError(
            f"{names[0]} can't go anywhere it changes the paths between sites with {names[1]} somewhere it cuts a "
            f"datacenter off, on another device."
        )
    return random.choice(choices)


def place(lab: Lab, names: list[str], anywhere: bool) -> list[Fault]:
    """
    The faults to break: each named one in its usual place, or anywhere, one of its
    variants at random (a pair's, chosen together). A variant's key is that variant.
    """
    if not anywhere or any("@" in name for name in names):
        return [fault_named(name) for name in names]
    if len(names) == 1:
        return [random.choice(lab.variants.get(names[0]) or (lab.faults[names[0]],))]
    return anywhere_pair(lab, names)


def cli(inventory: Inventory, name: str, commands: list[str]) -> str:
    """Run commands in one CLI session on a lab device and return their output."""
    device = inventory.get(name)
    credentials = inventory.credentials_for(device)
    verify: str | bool = str(device.tls_ca) if device.tls_ca else True
    payload = {"jsonrpc": "2.0", "id": 1, "method": "cli", "params": {"commands": commands, "output-format": "text"}}
    for attempt in range(2):
        try:
            with httpx.Client(
                base_url=f"https://{device.host}",
                auth=(credentials.username, credentials.password()),
                verify=verify,
                timeout=60.0,
            ) as client:
                response = client.post("/jsonrpc", json=payload)
                response.raise_for_status()
        except httpx.HTTPError as error:
            raise GremlinError(f"{name}: {type(error).__name__}: {error}") from error
        body = response.json()
        if "error" not in body:
            return "".join(str(item) for item in body["result"])
        message = str(body["error"].get("message", body["error"]))
        # Now and then SR Linux refuses a request with "Invalid session id" before running any of it, so a
        # second try is safe. One ended a run of the gremlin's checks after 59 faults.
        if "Invalid session id" not in message or attempt:
            raise GremlinError(f"{name}: {message}")
    raise AssertionError("unreachable")


def commit(inventory: Inventory, name: str, commands: tuple[str, ...]) -> None:
    """Apply commands to a device's running configuration in one commit."""
    cli(inventory, name, ["enter candidate private", *commands, "commit now"])


def in_container(lab: Lab, name: str, commands: tuple[str, ...]) -> str:
    """Run shell commands, one at a time, in a lab device's container, beneath its network OS, and return their output."""
    if not lab.containers:
        raise GremlinError(f"The gremlin doesn't know what containerlab calls the {lab.name} lab's containers.")
    # Docker, not podman, which a shell may still point at (see CLAUDE.md): this machine's, or the lab's own.
    environment = {name: value for name, value in os.environ.items() if name != "DOCKER_HOST"}
    remote = os.environ.get(LAB_DOCKER, "").strip()
    if remote:
        environment["DOCKER_HOST"] = remote
    output = []
    for command in commands:
        try:
            done = subprocess.run(
                ["docker", "exec", f"{lab.containers}{name}", *shlex.split(command)],
                capture_output=True, text=True, timeout=30, env=environment,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise GremlinError(f"{name}: {command}: {error}") from error
        if done.returncode != 0:
            said = (done.stderr or done.stdout).strip()
            if remote and any(sign in said.lower() for sign in ("permission denied", "cannot connect", "error during connect")):
                raise GremlinError(f"The lab's Docker, at {remote} (${LAB_DOCKER}), refused: {said}")
            if "permission denied" in said.lower():
                raise GremlinError(
                    f"Docker refused: {said}. A fault beneath the network OS needs the docker group. A tmux server "
                    "started before you joined it doesn't have it: run the gremlin as sg docker -c '...', or restart tmux."
                )
            raise GremlinError(f"{name}: {command}: {said}")
        output.append(done.stdout)
    return "".join(output)


def answers(
    inventory: Inventory, device: str, destination: str, source: str | None, tries: int = 1, network_instance: str = "default"
) -> bool:
    """Whether a ping from a device, optionally from one of its addresses, gets a reply to any of its tries."""
    command = f"ping {destination} network-instance {network_instance} -c {tries} -i 0.2 -W 1"
    command += f" -I {source}" if source else ""
    try:
        output = cli(inventory, device, [command])
    except GremlinError as error:
        # SR Linux reports an unanswered ping as an error, with ping's output inside it.
        output = str(error)
    received = re.search(r"(\d+) received", output)
    return received is not None and received.group(1) != "0"


def routing_wrong(inventory: Inventory, lab: Lab) -> list[str]:
    """
    What the lab's routing says is still wrong: a router without all of its full OSPF
    neighbors, or all of its established BGP sessions. Read through NetGPT's drivers,
    so a router on any platform the inventory has counts.
    """

    async def read(name: str) -> list[str]:
        wrong = []
        try:
            async with connect(inventory, name) as platform:
                if name in lab.adjacencies:
                    found = sum(neighbor.state == "full" for neighbor in await platform.ospf_neighbors())
                    if found != lab.adjacencies[name]:
                        wrong.append(f"{name} has {found} full OSPF neighbors, not {lab.adjacencies[name]}")
                if name in lab.sessions:
                    found = sum(session.state == "Established" for session in await platform.bgp_sessions())
                    if found != lab.sessions[name]:
                        wrong.append(f"{name} has {found} established BGP sessions, not {lab.sessions[name]}")
        except PlatformError as error:
            wrong.append(f"{name} couldn't be read: {error}")
        return wrong

    async def every() -> list[list[str]]:
        return await asyncio.gather(*(read(name) for name in dict.fromkeys([*lab.adjacencies, *lab.sessions])))

    return [line for lines in asyncio.run(every()) for line in lines]


def settle(inventory: Inventory, lab: Lab, timeout: float | None = None) -> list[str]:
    """
    Wait for the lab to be whole: every probe answering, every OSPF adjacency full,
    and every BGP session established. A repaired interface takes a moment to come
    back, an adjacency longer, and a BGP session's routes longer still. Returns what
    is still wrong when time runs out (the lab's settles, unless timeout says).
    """
    deadline = time.monotonic() + (lab.settles if timeout is None else timeout)
    probes = [Probe(*probe) for probe in lab.probes]

    def unanswered(probe: Probe) -> bool:
        return not answers(inventory, probe.device, probe.destination, probe.source, lab.tries, probe.network_instance)

    while True:
        # The pings run side by side, from several devices, and the routing is read meanwhile.
        with ThreadPoolExecutor(max_workers=8) as pool:
            routing = pool.submit(routing_wrong, inventory, lab)
            failed = list(pool.map(unanswered, probes))
            wrong = [
                f"{probe.device} to {probe.destination}"
                + (f" from {probe.source}" if probe.source else "")
                + (f" in {probe.network_instance}" if probe.network_instance != "default" else "")
                for probe, missed in zip(probes, failed) if missed
            ] + routing.result()
        if not wrong or time.monotonic() > deadline:
            return wrong
        time.sleep(2)


def dry_run(inventory: Inventory, lab: Lab, fault: Fault) -> str | None:
    """
    Check a fault against the running configuration without committing anything:
    its break must be valid and change something, and its repair must undo the
    break exactly. Returns what is wrong, or None. A lossy cable can't be tried
    without breaking it, so its port must be there, losing nothing yet.
    """
    if fault.container_breaks:
        port = linux_name(fault.where.split(":", 1)[1])
        try:
            found = in_container(lab, fault.device, (f"tc qdisc show dev {port}",))
        except GremlinError as error:
            return str(error)
        if "netem" in found:
            return f"{port} already has netem on it; is it already broken?\n{found.strip()}"
    if not fault.breaks:
        return None
    broken = cli(inventory, fault.device, ["enter candidate private", *fault.breaks, "commit validate", "diff", "discard now"])
    if not broken.replace(VALID, "").replace(DISCARDED, "").strip():
        return "breaking it changes nothing; is it already broken?"
    left = cli(inventory, fault.device, ["enter candidate private", *fault.breaks, *fault.repairs, "diff", "discard now"])
    left = left.replace(DISCARDED, "").strip()
    if left:
        return f"repairing it leaves changes behind:\n{left}"
    return None


def complaint(faults: list[Fault]) -> str:
    """What users report: one fault's complaint, or each of several, numbered."""
    if len(faults) == 1:
        return faults[0].complaint
    return " ".join(f"({number}) {fault.complaint}" for number, fault in enumerate(faults, 1))


def broken(lab: Lab) -> tuple[list[Fault], str] | None:
    """The faults the gremlin committed in a lab, and when, if they haven't been repaired."""
    if not lab.state.exists():
        return None
    state = json.loads(lab.state.read_text())
    return [fault_named(name) for name in state.get("faults") or [state["fault"]]], state["broken"]


def inflict(inventory: Inventory, lab: Lab, faults: list[Fault]) -> None:
    """
    Commit a fault, or a pair, and remember them. Only on a whole lab, so the
    symptoms are all theirs.
    """
    if broken(lab) is not None:
        raise GremlinError(
            f"The gremlin has already broken something. Put it back first: python lab/gremlin.py --lab {lab.name} repair"
        )
    wrong = settle(inventory, lab)
    if wrong:
        raise GremlinError(f"The lab isn't whole, so a fault's symptoms would be muddled: {', '.join(wrong)}.")
    for fault in faults:
        if fault.breaks:
            commit(inventory, fault.device, fault.breaks)
        if fault.container_breaks:
            in_container(lab, fault.device, fault.container_breaks)
    keys = [fault.key for fault in faults]
    lab.state.write_text(json.dumps({"faults": keys, "broken": datetime.now().isoformat(timespec="seconds")}) + "\n")
    time.sleep(max(fault.takes for fault in faults))  # After the record, so a break interrupted here can still be repaired.


def mend(inventory: Inventory, lab: Lab, faults: list[Fault]) -> None:
    """Commit faults' repairs, and forget them if they are what the gremlin committed."""
    found = broken(lab)
    for fault in reversed(faults):
        if fault.container_repairs:
            in_container(lab, fault.device, fault.container_repairs)
        if fault.repairs:
            commit(inventory, fault.device, fault.repairs)
    if found is not None and found[0] == faults:
        lab.state.unlink()


def break_something(inventory: Inventory, lab: Lab, names: list[str] | None, pair: bool, anywhere: bool) -> None:
    if not names:
        names = list(random.choice(lab.pairs)) if pair else [random.choice(list(lab.faults))]
    faults = place(lab, names, anywhere)
    inflict(inventory, lab, faults)
    print(f"The gremlin broke something. The complaint:\n\n    {complaint(faults)}\n")
    print(f"Ask NetGPT why. `python lab/gremlin.py --lab {lab.name} reveal` says what it did, and `repair` puts it back.")


def reveal(lab: Lab) -> None:
    found = broken(lab)
    if found is None:
        print("Nothing is broken, as far as the gremlin knows.")
        return
    faults, when = found
    for fault in faults:
        print(f"{label(fault)}, since {when}:\n\n    {fault.answer}\n\nThe gremlin ran:")
        for command in fault.breaks:
            print(f"    {command}")
        for command in fault.container_breaks:
            print(f"    {command}    (in {lab.containers}{fault.device})")
        print()


def repair(inventory: Inventory, lab: Lab, names: list[str] | None) -> None:
    """Put back the faults the gremlin committed, or named ones (if its record is lost)."""
    found = broken(lab)
    if not names and found is None:
        print("Nothing is broken, as far as the gremlin knows.")
        return
    faults = [fault_named(name) for name in names] if names else found[0]
    mend(inventory, lab, faults)
    wrong = settle(inventory, lab)
    repaired = ", ".join(label(fault) for fault in faults)
    print(f"Repaired {repaired}.", f"Still wrong: {', '.join(wrong)}." if wrong else "The lab is whole.")


def check(inventory: Inventory, lab: Lab) -> bool:
    if broken(lab) is not None:
        raise GremlinError("The checks compare against the running configuration. Repair the lab first.")
    passed = True
    faults = [fault for variants in lab.variants.values() for fault in variants] or list(lab.faults.values())
    for fault in faults:
        problem = dry_run(inventory, lab, fault)
        passed = passed and problem is None
        print(f"{label(fault)}: {problem or 'ok'}")
    for pair in lab.pairs:
        devices = {lab.faults[name].device for name in pair}
        if len(devices) < len(pair):
            passed = False
            print(f"{' + '.join(pair)}: both on {devices.pop()}; a pair's faults belong on different devices")
        if lab.variants:
            try:
                anywhere_pair(lab, list(pair))
            except GremlinError as error:
                passed = False
                print(f"{' + '.join(pair)}: {error}")
    return passed


def main() -> None:
    parser = argparse.ArgumentParser(description="Break one thing in the lab on purpose, and put it back.")
    parser.add_argument("action", choices=["break", "reveal", "repair", "check"], help="What the gremlin should do.")
    parser.add_argument("--lab", choices=list(LABS), default="fabric", help="The lab (default: %(default)s).")
    parser.add_argument(
        "--fault", nargs="+", help="The faults to break or repair, by name or variant (fault@place). Break: one at random."
    )
    parser.add_argument("--pair", action="store_true", help="Break two faults at once, a pair of the lab's at random.")
    parser.add_argument(
        "--anywhere", action="store_true", help="Break each fault in one of its places at random, not its usual one."
    )
    parser.add_argument("--inventory", type=Path, help="The lab's inventory (default: the lab's own).")
    args = parser.parse_args()
    lab = LABS[args.lab]
    for name in args.fault or []:
        fault = name.split("@", 1)[0]
        if fault not in FAULTS:
            sys.exit(f"No fault is called {fault}. The {lab.name} lab's are {', '.join(lab.faults)}.")
        if fault not in lab.faults:
            sys.exit(f"{fault} is a fault in the {LAB_OF[fault].name} lab. Pass --lab {LAB_OF[fault].name}.")
        if "@" in name and name not in VARIANTS:
            places = ", ".join(variant.key for variant in lab.variants.get(fault, ()))
            sys.exit(f"{fault} doesn't go at {name.split('@', 1)[1]}. It goes at {places or 'its usual place only'}.")
    if args.anywhere and not lab.variants:
        sys.exit(f"The {lab.name} lab's faults each have one place.")
    inventory = Inventory.load(args.inventory or lab.inventory)
    try:
        if args.action == "break":
            break_something(inventory, lab, args.fault, args.pair, args.anywhere)
        elif args.action == "reveal":
            reveal(lab)
        elif args.action == "repair":
            repair(inventory, lab, args.fault)
        elif not check(inventory, lab):
            sys.exit(1)
    except GremlinError as error:
        sys.exit(str(error))


if __name__ == "__main__":
    main()
