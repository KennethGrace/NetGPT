"""The make_configs module writes the enterprise lab's startup configs from one table of its links and addresses.

Change the tables here and run it again, rather than editing a config by hand: each router's
ports, addresses, and neighbors are written from the same entries as its neighbors'.

    python lab/enterprise/make_configs.py
"""
import argparse
from pathlib import Path
from typing import Dict, List, Optional, Tuple

HEADER_SRL = "# {name}: {what}. Written by ../make_configs.py: change it there.\n"


# The datacenter fabric's IP MTU. VXLAN adds 50 bytes to each frame, so at SR Linux's default of 1500 a
# full-size packet into the fabric was dropped: pings passed, and every TCP flow stalled on its first full
# segment. The ports themselves are 9232.
FABRIC_MTU = 9000


def srl_routed(port: str, address: str, description: str, ip_mtu: Optional[int] = None) -> List[str]:
    """An SR Linux routed port with one IPv4 address on subinterface 0, and its IP MTU if not the default."""
    lines = [
        f'set / interface {port} description "{description}"',
        f"set / interface {port} admin-state enable",
        f"set / interface {port} subinterface 0 ipv4 admin-state enable",
        f"set / interface {port} subinterface 0 ipv4 address {address}",
    ]
    if ip_mtu is not None:
        lines.append(f"set / interface {port} subinterface 0 ip-mtu {ip_mtu}")
    return lines


def srl_bridged(port: str, description: str) -> List[str]:
    """An SR Linux access port: untagged, bridged on subinterface 0."""
    return [
        f'set / interface {port} description "{description}"',
        f"set / interface {port} admin-state enable",
        f"set / interface {port} subinterface 0 type bridged",
        f"set / interface {port} subinterface 0 admin-state enable",
    ]


def srl_system(address: str) -> List[str]:
    return [
        "set / interface system0 admin-state enable",
        "set / interface system0 subinterface 0 ipv4 admin-state enable",
        f"set / interface system0 subinterface 0 ipv4 address {address}/32",
    ]


def srl_lag(lag: str, members: List[Tuple[str, str]], speed: str, tagged: bool,
            key: int | None = None, system_mac: str | None = None, description: str = "") -> List[str]:
    lines = []
    for port, member_description in members:
        lines += [
            f'set / interface {port} description "{member_description}"',
            f"set / interface {port} admin-state enable",
            f"set / interface {port} ethernet aggregate-id {lag}",
        ]
    lines += [
        f'set / interface {lag} description "{description}"',
        f"set / interface {lag} admin-state enable",
    ]
    if tagged:
        lines.append(f"set / interface {lag} vlan-tagging true")
    lines += [
        f"set / interface {lag} lag lag-type lacp",
        f"set / interface {lag} lag member-speed {speed}",
        f"set / interface {lag} lag lacp interval FAST",
        f"set / interface {lag} lag lacp lacp-mode ACTIVE",
    ]
    if key is not None:
        lines.append(f"set / interface {lag} lag lacp admin-key {key}")
    if system_mac is not None:
        lines.append(f"set / interface {lag} lag lacp system-id-mac {system_mac}")
    return lines


# ---------------------------------------------------------------------------------------------
# HQ access switches (SR Linux): one LACP bundle across both cores (an ESI-LAG there), VLAN 110 and 120 as MAC-VRFs.

ACCESS = {
    "hq-acc1": {"users": [("ethernet-1/1", "hq-user1"), ("ethernet-1/2", "user port")],
                "voice": [("ethernet-1/11", "hq-phone1"), ("ethernet-1/12", "phone port")]},
    "hq-acc2": {"users": [("ethernet-1/1", "hq-user2"), ("ethernet-1/2", "user port")],
                "voice": [("ethernet-1/11", "phone port"), ("ethernet-1/12", "phone port")]},
    "hq-acc3": {"users": [("ethernet-1/1", "hq-user3"), ("ethernet-1/2", "user port")],
                "voice": [("ethernet-1/11", "hq-phone2"), ("ethernet-1/12", "phone port")]},
}


# LLDP on every port but the management port. containerlab's management network is one bridge that
# passes LLDP, so on mgmt0 each SR Linux device heard every other and the edges: 13 neighbors a
# device, which no out-of-band network shows, in every answer lldp_neighbors gives.
SRL_LLDP = ["set / system lldp admin-state enable", "set / system lldp interface mgmt0 admin-state disable"]


def access(name: str) -> str:
    ports = ACCESS[name]
    lines = list(SRL_LLDP)
    lines += srl_lag("lag1", [("ethernet-1/49", "to hq-core1"), ("ethernet-1/50", "to hq-core2")], "100G", True,
                     description="uplink to the cores")
    for vlan in (110, 120):
        lines += [
            f"set / interface lag1 subinterface {vlan} type bridged",
            f"set / interface lag1 subinterface {vlan} admin-state enable",
            f"set / interface lag1 subinterface {vlan} vlan encap single-tagged vlan-id {vlan}",
        ]
    for port, description in ports["users"] + ports["voice"]:
        lines += srl_bridged(port, description)
    for vlan, role in ((110, "users"), (120, "voice")):
        lines += [
            f"set / network-instance vlan{vlan} type mac-vrf",
            f"set / network-instance vlan{vlan} admin-state enable",
            f'set / network-instance vlan{vlan} description "{role}"',
            f"set / network-instance vlan{vlan} interface lag1.{vlan}",
        ]
        for port, _ in ports[role]:
            lines.append(f"set / network-instance vlan{vlan} interface {port}.0")
        lines.append(f"set / network-instance vlan{vlan} bridge-table mac-learning aging age-time 14400")
    return HEADER_SRL.format(name=name, what="HQ access switch, one LACP bundle across both cores") + "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------------------------
# The datacenter fabric (SR Linux): eBGP underlay, iBGP EVPN overlay in AS 65500 with the spines
# as route reflectors.

SPINES = {"dc-spine1": "10.255.1.1", "dc-spine2": "10.255.1.2"}
LEAVES = {  # name: (system0, underlay AS, [(port, spine, address, spine address)])
    "dc-leaf1": ("10.255.1.11", 65101, [("ethernet-1/49", "dc-spine1", "10.254.1.1/31", "10.254.1.0"),
                                        ("ethernet-1/50", "dc-spine2", "10.254.1.9/31", "10.254.1.8")]),
    "dc-leaf2": ("10.255.1.12", 65102, [("ethernet-1/49", "dc-spine1", "10.254.1.3/31", "10.254.1.2"),
                                        ("ethernet-1/50", "dc-spine2", "10.254.1.11/31", "10.254.1.10")]),
    "dc-border1": ("10.255.1.21", 65103, [("ethernet-1/49", "dc-spine1", "10.254.1.5/31", "10.254.1.4"),
                                          ("ethernet-1/50", "dc-spine2", "10.254.1.13/31", "10.254.1.12")]),
    "dc-border2": ("10.255.1.22", 65104, [("ethernet-1/49", "dc-spine1", "10.254.1.7/31", "10.254.1.6"),
                                          ("ethernet-1/50", "dc-spine2", "10.254.1.15/31", "10.254.1.14")]),
}
SPINE_PORTS = {"dc-leaf1": "ethernet-1/1", "dc-leaf2": "ethernet-1/2", "dc-border1": "ethernet-1/3",
               "dc-border2": "ethernet-1/4"}


def underlay_policy() -> List[str]:
    return [
        "set / routing-policy prefix-set loopbacks prefix 10.255.1.0/24 mask-length-range 32..32",
        "set / routing-policy policy underlay statement 10 match prefix prefix-set loopbacks",
        "set / routing-policy policy underlay statement 10 action policy-result accept",
        "set / routing-policy policy underlay default-action policy-result reject",
    ]


def default_bgp(router_id: str, asn: int) -> List[str]:
    return [
        "set / network-instance default protocols bgp admin-state enable",
        f"set / network-instance default protocols bgp autonomous-system {asn}",
        f"set / network-instance default protocols bgp router-id {router_id}",
        "set / network-instance default protocols bgp afi-safi ipv4-unicast admin-state enable",
        "set / network-instance default protocols bgp afi-safi ipv4-unicast multipath ebgp maximum-paths 4",
        "set / network-instance default protocols bgp group underlay import-policy [ underlay ]",
        "set / network-instance default protocols bgp group underlay export-policy [ underlay ]",
        "set / network-instance default protocols bgp group overlay peer-as 65500",
        "set / network-instance default protocols bgp group overlay local-as as-number 65500",
        "set / network-instance default protocols bgp group overlay afi-safi evpn admin-state enable",
        "set / network-instance default protocols bgp group overlay afi-safi ipv4-unicast admin-state disable",
        f"set / network-instance default protocols bgp group overlay transport local-address {router_id}",
    ]


def spine(name: str) -> str:
    router_id = SPINES[name]
    index = 0 if name == "dc-spine1" else 1
    lines = list(SRL_LLDP)
    ports = []
    for leaf, (leaf_id, leaf_as, links) in LEAVES.items():
        port = SPINE_PORTS[leaf]
        _, _, leaf_address, spine_address = links[index]
        lines += srl_routed(port, f"{spine_address}/31", f"to {leaf}", FABRIC_MTU)
        ports.append(port)
    lines += srl_system(router_id)
    lines += ["set / network-instance default type default", f"set / network-instance default router-id {router_id}"]
    lines += [f"set / network-instance default interface {port}.0" for port in ports]
    lines.append("set / network-instance default interface system0.0")
    lines += underlay_policy()
    lines += default_bgp(router_id, 65100)
    lines += [
        "set / network-instance default protocols bgp group overlay route-reflector client true",
        f"set / network-instance default protocols bgp group overlay route-reflector cluster-id {router_id}",
    ]
    for leaf, (leaf_id, leaf_as, links) in LEAVES.items():
        leaf_address = links[index][2].split("/")[0]
        lines += [
            f"set / network-instance default protocols bgp neighbor {leaf_address} peer-group underlay",
            f"set / network-instance default protocols bgp neighbor {leaf_address} peer-as {leaf_as}",
            f"set / network-instance default protocols bgp neighbor {leaf_address} description {leaf}",
        ]
    for leaf, (leaf_id, _, _) in LEAVES.items():
        lines += [
            f"set / network-instance default protocols bgp neighbor {leaf_id} peer-group overlay",
            f"set / network-instance default protocols bgp neighbor {leaf_id} description {leaf}",
        ]
    return HEADER_SRL.format(name=name, what="datacenter spine, EVPN route reflector") + "\n".join(lines) + "\n"


def fabric_attachment(name: str) -> List[str]:
    """A leaf's uplinks, system0, and BGP to both spines (underlay and overlay)."""
    router_id, asn, links = LEAVES[name]
    lines = list(SRL_LLDP)
    for port, spine_name, address, _ in links:
        lines += srl_routed(port, address, f"to {spine_name}", FABRIC_MTU)
    lines += srl_system(router_id)
    lines += ["set / network-instance default type default", f"set / network-instance default router-id {router_id}"]
    lines += [f"set / network-instance default interface {port}.0" for port, _, _, _ in links]
    lines.append("set / network-instance default interface system0.0")
    lines += underlay_policy()
    lines += default_bgp(router_id, asn)
    for _, spine_name, _, spine_address in links:
        lines += [
            f"set / network-instance default protocols bgp neighbor {spine_address} peer-group underlay",
            f"set / network-instance default protocols bgp neighbor {spine_address} peer-as 65100",
            f"set / network-instance default protocols bgp neighbor {spine_address} description {spine_name}",
        ]
    for spine_name, spine_id in SPINES.items():
        lines += [
            f"set / network-instance default protocols bgp neighbor {spine_id} peer-group overlay",
            f"set / network-instance default protocols bgp neighbor {spine_id} description {spine_name}",
        ]
    return lines


def vxlan(index: int, kind: str, vni: int) -> List[str]:
    return [
        f"set / tunnel-interface vxlan1 vxlan-interface {index} type {kind}",
        f"set / tunnel-interface vxlan1 vxlan-interface {index} ingress vni {vni}",
        f"set / tunnel-interface vxlan1 vxlan-interface {index} egress source-ip use-system-ipv4-address",
    ]


def evpn_instance(instance: str, index: int, evi: int, ecmp: int) -> List[str]:
    base = f"set / network-instance {instance} protocols"
    return [
        f"{base} bgp-evpn bgp-instance 1 admin-state enable",
        f"{base} bgp-evpn bgp-instance 1 vxlan-interface vxlan1.{index}",
        f"{base} bgp-evpn bgp-instance 1 evi {evi}",
        f"{base} bgp-evpn bgp-instance 1 ecmp {ecmp}",
        f"{base} bgp-vpn bgp-instance 1 route-target export-rt target:65500:{evi}",
        f"{base} bgp-vpn bgp-instance 1 route-target import-rt target:65500:{evi}",
    ]


def prod_vrf(interfaces: List[str]) -> List[str]:
    lines = vxlan(1000, "routed", 11000)
    lines += [
        "set / network-instance prod type ip-vrf",
        "set / network-instance prod admin-state enable",
        'set / network-instance prod description "production tenant"',
    ]
    lines += [f"set / network-instance prod interface {interface}" for interface in interfaces]
    lines.append("set / network-instance prod vxlan-interface vxlan1.1000")
    lines += evpn_instance("prod", 1000, 1000, 4)
    return lines


SERVER_LEAVES = {  # leaf: {vlan: [(port, description)]}; lag1 is dc-app1's ESI-LAG on both leaves
    "dc-leaf1": {10: [("lag1", "dc-app1")], 20: [("ethernet-1/2", "dc-db1")]},
    "dc-leaf2": {10: [("lag1", "dc-app1"), ("ethernet-1/2", "dc-app2")], 20: []},
}
VLANS = {10: ("app", "10.50.10.1/24"), 20: ("db", "10.50.20.1/24")}


def leaf(name: str) -> str:
    lines = fabric_attachment(name)
    lines += srl_lag("lag1", [("ethernet-1/1", "dc-app1")], "25G", False, key=11, system_mac="00:00:00:00:00:11",
                     description="dc-app1, ESI-LAG with the other server leaf")
    lines += ["set / interface lag1 subinterface 0 type bridged", "set / interface lag1 subinterface 0 admin-state enable"]
    for vlan, ports in SERVER_LEAVES[name].items():
        for port, description in ports:
            if port != "lag1":
                lines += srl_bridged(port, description)
    lines.append("set / interface irb0 admin-state enable")
    for vlan, (role, gateway) in VLANS.items():
        irb = f"set / interface irb0 subinterface {vlan}"
        lines += [
            f'{irb} description "{role} gateway"',
            f"{irb} admin-state enable",
            f"{irb} ipv4 admin-state enable",
            f"{irb} ipv4 address {gateway} anycast-gw true",
            f"{irb} ipv4 address {gateway} primary",
            f"{irb} ipv4 arp learn-unsolicited true",
            f"{irb} ipv4 arp host-route populate dynamic",
            f"{irb} ipv4 arp evpn advertise dynamic",
            f"{irb} anycast-gw virtual-router-id 1",
        ]
    for vlan, (role, _) in VLANS.items():
        lines += vxlan(vlan, "bridged", 10000 + vlan)
        instance = f"vlan{vlan}"
        lines += [
            f"set / network-instance {instance} type mac-vrf",
            f"set / network-instance {instance} admin-state enable",
            f'set / network-instance {instance} description "{role}"',
        ]
        for port, _ in SERVER_LEAVES[name][vlan]:
            lines.append(f"set / network-instance {instance} interface {port}.0")
        lines += [
            f"set / network-instance {instance} interface irb0.{vlan}",
            f"set / network-instance {instance} vxlan-interface vxlan1.{vlan}",
        ]
        lines += evpn_instance(instance, vlan, vlan, 2)
    lines += prod_vrf(["irb0.10", "irb0.20"])
    es = "set / system network-instance protocols evpn ethernet-segments bgp-instance 1 ethernet-segment es-app1"
    lines += [
        f"{es} admin-state enable",
        f"{es} esi 00:11:11:11:11:11:11:00:00:01",
        f"{es} multi-homing-mode all-active",
        f"{es} interface lag1",
        "set / system network-instance protocols bgp-vpn bgp-instance 1",
    ]
    return HEADER_SRL.format(name=name, what="datacenter server leaf, symmetric IRB in prod") + "\n".join(lines) + "\n"


BORDERS = {  # name: [(port, core, address, core address)]
    "dc-border1": [("ethernet-1/1", "hq-core1", "10.254.2.1/31", "10.254.2.0"),
                   ("ethernet-1/2", "hq-core2", "10.254.2.3/31", "10.254.2.2")],
    "dc-border2": [("ethernet-1/1", "hq-core1", "10.254.2.5/31", "10.254.2.4"),
                   ("ethernet-1/2", "hq-core2", "10.254.2.7/31", "10.254.2.6")],
}


def border(name: str) -> str:
    router_id, asn, _ = LEAVES[name]
    lines = fabric_attachment(name)
    for port, core, address, _ in BORDERS[name]:
        lines += srl_routed(port, address, f"to {core}")
    lines += prod_vrf([f"{port}.0" for port, _, _, _ in BORDERS[name]])
    # The cores get the datacenter's subnets, not its hosts' /32s; the datacenter takes everything the cores
    # send but its own subnets (which come back from the other border through the cores).
    lines += [
        "set / routing-policy prefix-set dc-subnets prefix 10.50.0.0/16 mask-length-range 16..24",
        "set / routing-policy prefix-set dc-any prefix 10.50.0.0/16 mask-length-range 16..32",
        "set / routing-policy policy to-core statement 10 match prefix prefix-set dc-subnets",
        "set / routing-policy policy to-core statement 10 match protocol bgp-evpn",
        "set / routing-policy policy to-core statement 10 action policy-result accept",
        "set / routing-policy policy to-core default-action policy-result reject",
        "set / routing-policy policy from-core statement 10 match prefix prefix-set dc-any",
        "set / routing-policy policy from-core statement 10 action policy-result reject",
        "set / routing-policy policy from-core default-action policy-result accept",
    ]
    bgp = "set / network-instance prod protocols bgp"
    # eBGP from the cores is preferred to the same route from the other border over EVPN (170).
    lines += [
        f"{bgp} admin-state enable",
        f"{bgp} autonomous-system {asn}",
        f"{bgp} router-id {router_id}",
        f"{bgp} preference ebgp 100",
        f"{bgp} afi-safi ipv4-unicast admin-state enable",
        f"{bgp} afi-safi ipv4-unicast multipath ebgp maximum-paths 2",
        f"{bgp} group core peer-as 65000",
        f"{bgp} group core import-policy [ from-core ]",
        f"{bgp} group core export-policy [ to-core ]",
    ]
    for _, core, _, core_address in BORDERS[name]:
        lines += [
            f"{bgp} neighbor {core_address} peer-group core",
            f"{bgp} neighbor {core_address} description {core}",
        ]
    return HEADER_SRL.format(name=name, what="datacenter border leaf, eBGP in prod to the HQ cores") + "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------------------------
# Branches (SR Linux): eBGP to the carriers, announcing only their own prefixes.

BRANCHES = {  # name: (system0, AS, LAN gateway, [(port, carrier, address, carrier address, carrier AS, local pref)])
    "br1": ("10.255.2.1", 65201, "10.21.10.1/24", [("ethernet-1/1", "carrier-a", "100.64.1.3/31", "100.64.1.2", 64500, 200),
                                                  ("ethernet-1/2", "carrier-b", "100.64.2.3/31", "100.64.2.2", 64501, 100)]),
    "br2": ("10.255.2.2", 65202, "10.22.10.1/24", [("ethernet-1/1", "carrier-a", "100.64.1.5/31", "100.64.1.4", 64500, 100)]),
    "br3": ("10.255.2.3", 65203, "10.23.10.1/24", [("ethernet-1/1", "carrier-b", "100.64.2.5/31", "100.64.2.4", 64501, 100)]),
}


def branch(name: str) -> str:
    router_id, asn, gateway, carriers = BRANCHES[name]
    lan = gateway.rsplit(".", 1)[0] + ".0/24"
    lines = list(SRL_LLDP)
    for port, carrier, address, _, _, _ in carriers:
        lines += srl_routed(port, address, f"WAN to {carrier}")
    lines += srl_routed("ethernet-1/10", gateway, f"{name} LAN")
    lines += srl_system(router_id)
    lines += ["set / network-instance default type default", f"set / network-instance default router-id {router_id}"]
    lines += [f"set / network-instance default interface {port}.0" for port, _, _, _, _, _ in carriers]
    lines += ["set / network-instance default interface ethernet-1/10.0", "set / network-instance default interface system0.0"]
    lines += [
        f"set / routing-policy prefix-set {name} prefix {lan} mask-length-range exact",
        f"set / routing-policy prefix-set {name} prefix {router_id}/32 mask-length-range exact",
        f"set / routing-policy policy own-prefixes statement 10 match prefix prefix-set {name}",
        "set / routing-policy policy own-prefixes statement 10 action policy-result accept",
        "set / routing-policy policy own-prefixes default-action policy-result reject",
    ]
    for _, carrier, _, _, _, preference in carriers:
        policy = f"set / routing-policy policy from-{carrier}"
        if preference != 100:
            lines += [
                f"{policy} statement 10 action bgp local-preference set {preference}",
                f"{policy} statement 10 action policy-result accept",
            ]
        lines.append(f"{policy} default-action policy-result accept")
    bgp = "set / network-instance default protocols bgp"
    lines += [
        f"{bgp} admin-state enable",
        f"{bgp} autonomous-system {asn}",
        f"{bgp} router-id {router_id}",
        f"{bgp} afi-safi ipv4-unicast admin-state enable",
    ]
    for _, carrier, _, carrier_address, carrier_as, _ in carriers:
        lines += [
            f"{bgp} group {carrier} peer-as {carrier_as}",
            f"{bgp} group {carrier} import-policy [ from-{carrier} ]",
            f"{bgp} group {carrier} export-policy [ own-prefixes ]",
            f"{bgp} neighbor {carrier_address} peer-group {carrier}",
            f"{bgp} neighbor {carrier_address} description {carrier}",
        ]
    return HEADER_SRL.format(name=name, what="branch router, eBGP to its carriers") + "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------------------------
# HQ cores (Junos, vJunos-switch: an EX9214): each access switch on an all-active EVPN ESI-LAG across
# both cores, VLAN 110 and 120 carried between them over VXLAN, and routed at both behind one virtual
# gateway address (.1). OSPF area 0, iBGP route reflectors with EVPN between the cores, eBGP to the borders.
# OSPF carries only the loopbacks and the links between routers; every prefix is in BGP. With the
# VLANs in OSPF too, the WAN routers' active route to them was OSPF's (preference 10, BGP's 170),
# and their export to the carriers, which takes BGP routes, never sent them to the branches.

CORES = {
    "hq-core1": {"id": "10.255.0.1", "peer": "10.255.0.2", "peer_name": "hq-core2", "irb": 2,
                 "routed": [("ge-0/0/0", "hq-core2", "10.254.0.0/31", True), ("ge-0/0/1", "edge1", "10.254.0.2/31", True),
                            ("ge-0/0/2", "edge2", "10.254.0.4/31", True), ("ge-0/0/3", "wan1", "10.254.0.10/31", True),
                            ("ge-0/0/4", "wan2", "10.254.0.12/31", True),
                            ("ge-0/0/5", "dc-border1", "10.254.2.0/31", False),
                            ("ge-0/0/6", "dc-border2", "10.254.2.4/31", False)],
                 "borders": [("10.254.2.1", 65103, "dc-border1"), ("10.254.2.5", 65104, "dc-border2")]},
    "hq-core2": {"id": "10.255.0.2", "peer": "10.255.0.1", "peer_name": "hq-core1", "irb": 3,
                 "routed": [("ge-0/0/0", "hq-core1", "10.254.0.1/31", True), ("ge-0/0/1", "edge1", "10.254.0.6/31", True),
                            ("ge-0/0/2", "edge2", "10.254.0.8/31", True), ("ge-0/0/3", "wan1", "10.254.0.14/31", True),
                            ("ge-0/0/4", "wan2", "10.254.0.16/31", True),
                            ("ge-0/0/5", "dc-border1", "10.254.2.2/31", False),
                            ("ge-0/0/6", "dc-border2", "10.254.2.6/31", False)],
                 "borders": [("10.254.2.3", 65103, "dc-border1"), ("10.254.2.7", 65104, "dc-border2")]},
}
CLIENTS = [("10.255.0.11", "edge1"), ("10.255.0.12", "edge2"), ("10.255.0.21", "wan1"), ("10.255.0.22", "wan2")]
# Each access switch's bundle: the port on each core, the aggregate, and the switch. Both cores give a
# bundle the same ESI, LACP system ID, and key, so the access switch sees one partner.
CORE_BUNDLES = [("ge-0/0/7", 11, "hq-acc1"), ("ge-0/0/8", 12, "hq-acc2"), ("ge-0/0/9", 13, "hq-acc3")]
HQ_VLANS = {110: ("users", 10110), 120: ("voice", 10120)}
# The link between the cores carries their VXLAN, 50 bytes more than each frame it bridges. 9192 is the most
# vJunos-switch takes.
CORE_LINK_MTU = 9192


def junos_block(name: str, body: List[str]) -> List[str]:
    """A Junos configuration block: its name, its statements indented four spaces, and its closing brace."""
    return [f"{name} {{"] + ["    " + line for line in body] + ["}"]


def core(name: str) -> str:
    c = CORES[name]
    interfaces: List[str] = []
    for port, peer, address, _ in c["routed"]:
        body = [f'description "to {peer}";']
        if peer == c["peer_name"]:
            body.append(f"mtu {CORE_LINK_MTU};")
        body += junos_block("unit 0", junos_block("family inet", [f"address {address};"]))
        interfaces += junos_block(port, body)
    for port, number, switch in CORE_BUNDLES:
        member = junos_block("gigether-options", [f"802.3ad ae{number};"])
        interfaces += junos_block(port, [f'description "to {switch}";'] + member)
    for _, number, switch in CORE_BUNDLES:
        interfaces += junos_block(f"ae{number}", [
            f'description "to {switch}";',
            *junos_block("esi", [f"00:01:01:01:01:01:01:01:01:{number};", "all-active;"]),
            *junos_block("aggregated-ether-options", junos_block("lacp", [
                "active;", "periodic fast;", f"system-id 00:00:00:00:01:{number};", f"admin-key {number};"])),
            *junos_block("unit 0", junos_block("family ethernet-switching", [
                "interface-mode trunk;", *junos_block("vlan", ["members [ users voice ];"])])),
        ])
    irb: List[str] = []
    for vlan, (role, _) in HQ_VLANS.items():
        irb += junos_block(f"unit {vlan}", [f'description "{role}";'] + junos_block("family inet", junos_block(
            f"address 10.10.{vlan}.{c['irb']}/24", [f"virtual-gateway-address 10.10.{vlan}.1;"])))
    interfaces += junos_block("irb", irb)
    interfaces += junos_block("lo0", junos_block("unit 0", junos_block("family inet", [f"address {c['id']}/32;"])))

    vlans: List[str] = []
    for vlan, (role, vni) in HQ_VLANS.items():
        vlans += junos_block(role, [f"vlan-id {vlan};", f"l3-interface irb.{vlan};"] + junos_block("vxlan", [f"vni {vni};"]))

    ospf_interfaces: List[str] = []
    for port, _, _, ospf in c["routed"]:
        if ospf:
            ospf_interfaces += junos_block(f"interface {port}.0", ["interface-type p2p;"])
    ospf_interfaces += junos_block("interface lo0.0", ["passive;"])

    def bgp_group(group: str, body: List[str], neighbors: List[Tuple[str, List[str]]]) -> List[str]:
        lines = list(body)
        for address, statements in neighbors:
            lines += junos_block(f"neighbor {address}", statements)
        return junos_block(f"group {group}", lines)

    families = junos_block("family inet", ["unicast;"])
    bgp = bgp_group("core", [
        "type internal;", f"local-address {c['id']};", *families, *junos_block("family evpn", ["signaling;"]),
        # No next-hop-self between the cores: every next hop is a loopback OSPF reaches. With it,
        # each core reflected the clients' routes to the other with itself as the next hop, iBGP
        # multipath took both, and a flow hashed from one core to the other went back and forth.
        "export hq-lans;",
    ], [(c["peer"], [f"description {c['peer_name']};"])])
    bgp += bgp_group("hq-clients", [
        "type internal;", f"local-address {c['id']};", *families,
        f"cluster {c['id']};", "multipath;",
        # The borders' next hops are on links OSPF doesn't carry, so the clients get the cores' own.
        "export [ hq-lans external-next-hop-self ];",
    ], [(address, [f"description {client};"]) for address, client in CLIENTS])
    bgp += bgp_group("dc", [
        "type external;", *families, "export hq-lans;", *junos_block("multipath", ["multiple-as;"]),
    ], [(address, [f"description {border};", f"peer-as {asn};"]) for address, asn, border in c["borders"]])

    protocols = (
        junos_block("evpn", ["encapsulation vxlan;", "extended-vni-list all;"])
        + junos_block("lldp", ["port-id-subtype interface-name;", "interface all;", *junos_block("interface fxp0", ["disable;"])])
        + junos_block("ospf", ["reference-bandwidth 100g;", *junos_block("area 0.0.0.0", ospf_interfaces)])
        + junos_block("bgp", bgp)
    )
    policies = (
        junos_block("policy-statement hq-lans", junos_block("term lans", [
            *junos_block("from", ["protocol direct;", "route-filter 10.10.110.0/24 exact;",
                                  "route-filter 10.10.120.0/24 exact;"]),
            "then accept;"]))
        + junos_block("policy-statement external-next-hop-self", junos_block("term external", [
            *junos_block("from", ["protocol bgp;", "route-type external;"]),
            "then next-hop self;"]))
        + junos_block("policy-statement load-balance", ["then load-balance per-packet;"])
    )
    config = (
        junos_block("chassis", junos_block("aggregated-devices", junos_block("ethernet", ["device-count 16;"])))
        + junos_block("interfaces", interfaces)
        + junos_block("vlans", vlans)
        + junos_block("switch-options", ["vtep-source-interface lo0.0;", f"route-distinguisher {c['id']}:1;",
                                         "vrf-target target:65000:1;"])
        + junos_block("routing-options", [f"router-id {c['id']};", "autonomous-system 65000;",
                                          *junos_block("forwarding-table", ["export load-balance;"])])
        + junos_block("protocols", protocols)
        + junos_block("policy-options", policies)
    )
    head = (f"/* {name}: HQ campus core, with {c['peer_name']} an EVPN multihoming pair. Written by ../make_configs.py:\n"
            "   change it there. vrnetlab appends it to its base config (users, SSH, NETCONF, management). */")
    return head + "\n" + "\n".join(config) + "\n"


# ---------------------------------------------------------------------------------------------
# Internet edge (IOS-XE c8000v).

EDGES = {
    "edge1": {"id": "10.255.0.11", "nat": "192.0.2.1", "half": ("192.0.2.0", "255.255.255.128"),
              "inside": [("GigabitEthernet2", "hq-core1", "10.254.0.3"), ("GigabitEthernet3", "hq-core2", "10.254.0.7")],
              "isp": "isp-a", "isp_as": 64496, "address": "198.51.100.1", "isp_address": "198.51.100.0", "preference": 200},
    "edge2": {"id": "10.255.0.12", "nat": "192.0.2.129", "half": ("192.0.2.128", "255.255.255.128"),
              "inside": [("GigabitEthernet2", "hq-core1", "10.254.0.5"), ("GigabitEthernet3", "hq-core2", "10.254.0.9")],
              "isp": "isp-b", "isp_as": 64497, "address": "203.0.113.1", "isp_address": "203.0.113.0", "preference": 100},
}


def edge(name: str) -> str:
    e = EDGES[name]
    half, mask = e["half"]
    out = [
        f"! {name}: internet edge on {e['isp']}, with NAT. Written by ../make_configs.py: change it there.",
        "lldp run",
        "!",
        "interface GigabitEthernet1",
        " no lldp transmit",
        " no lldp receive",
        "!",
        "interface Loopback0",
        " description router ID and iBGP",
        f" ip address {e['id']} 255.255.255.255",
        " ip ospf 1 area 0",
        "!",
        "interface Loopback1",
        " description NAT address",
        f" ip address {e['nat']} 255.255.255.255",
        "!",
    ]
    for port, core_name, address in e["inside"]:
        out += [
            f"interface {port}",
            f" description to {core_name}",
            f" ip address {address} 255.255.255.254",
            " ip nat inside",
            " ip ospf network point-to-point",
            " ip ospf 1 area 0",
            " no shutdown",
            "!",
        ]
    out += [
        "interface GigabitEthernet4",
        f" description to {e['isp']}",
        f" ip address {e['address']} 255.255.255.254",
        " ip nat outside",
        " no shutdown",
        "!",
        "router ospf 1",
        f" router-id {e['id']}",
        " auto-cost reference-bandwidth 100000",
        "!",
        "router bgp 65000",
        f" bgp router-id {e['id']}",
        " bgp log-neighbor-changes",
        " neighbor 10.255.0.1 remote-as 65000",
        " neighbor 10.255.0.1 description hq-core1",
        " neighbor 10.255.0.1 update-source Loopback0",
        " neighbor 10.255.0.2 remote-as 65000",
        " neighbor 10.255.0.2 description hq-core2",
        " neighbor 10.255.0.2 update-source Loopback0",
        f" neighbor {e['isp_address']} remote-as {e['isp_as']}",
        f" neighbor {e['isp_address']} description {e['isp']}",
        " !",
        " address-family ipv4",
        "  network 192.0.2.0 mask 255.255.255.0",
        f"  network {half} mask {mask}",
        "  neighbor 10.255.0.1 activate",
        "  neighbor 10.255.0.1 next-hop-self",
        "  neighbor 10.255.0.2 activate",
        "  neighbor 10.255.0.2 next-hop-self",
        f"  neighbor {e['isp_address']} activate",
        f"  neighbor {e['isp_address']} prefix-list DEFAULT-ONLY in",
        f"  neighbor {e['isp_address']} prefix-list PUBLIC out",
        f"  neighbor {e['isp_address']} route-map FROM-ISP in",
        " exit-address-family",
        "!",
        "ip route 192.0.2.0 255.255.255.0 Null0",
        f"ip route {half} {mask} Null0",
        "!",
        "ip prefix-list DEFAULT-ONLY seq 5 permit 0.0.0.0/0",
        "ip prefix-list PUBLIC seq 5 permit 192.0.2.0/24",
        f"ip prefix-list PUBLIC seq 10 permit {half}/25",
        "!",
        "route-map FROM-ISP permit 10",
        f" set local-preference {e['preference']}",
        "!",
        "ip access-list standard NAT-INSIDE",
        " permit 10.0.0.0 0.255.255.255",
        " permit 100.64.0.0 0.63.255.255",
        "!",
        "ip nat inside source list NAT-INSIDE interface Loopback1 overload",
        "!",
    ]
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------------------------------------
# WAN routers (Junos Evolved): OSPF and iBGP to the cores, eBGP to a carrier.

WANS = {
    "wan1": {"id": "10.255.0.21", "core1": "10.254.0.11/31", "core2": "10.254.0.15/31", "carrier": "carrier-a",
             "carrier_as": 64500, "address": "100.64.1.1/31", "carrier_address": "100.64.1.0", "preference": 200},
    "wan2": {"id": "10.255.0.22", "core1": "10.254.0.13/31", "core2": "10.254.0.17/31", "carrier": "carrier-b",
             "carrier_as": 64501, "address": "100.64.2.1/31", "carrier_address": "100.64.2.0", "preference": 100},
}


def wan(name: str) -> str:
    w = WANS[name]
    return f"""/* {name}: WAN router on {w['carrier']}. Written by ../make_configs.py: change it there.
   vrnetlab appends it to its base config (users, SSH, NETCONF, management). */
interfaces {{
    et-0/0/0 {{
        description "to hq-core1";
        unit 0 {{
            family inet {{
                address {w['core1']};
            }}
        }}
    }}
    et-0/0/1 {{
        description "to hq-core2";
        unit 0 {{
            family inet {{
                address {w['core2']};
            }}
        }}
    }}
    et-0/0/2 {{
        description "WAN to {w['carrier']}";
        unit 0 {{
            family inet {{
                address {w['address']};
            }}
        }}
    }}
    lo0 {{
        unit 0 {{
            family inet {{
                address {w['id']}/32;
            }}
        }}
    }}
}}
routing-options {{
    router-id {w['id']};
    autonomous-system 65000;
}}
protocols {{
    lldp {{
        port-id-subtype interface-name;
        interface all;
    }}
    ospf {{
        reference-bandwidth 100g;
        area 0.0.0.0 {{
            interface et-0/0/0.0 {{
                interface-type p2p;
            }}
            interface et-0/0/1.0 {{
                interface-type p2p;
            }}
            interface lo0.0 {{
                passive;
            }}
        }}
    }}
    bgp {{
        group hq {{
            type internal;
            local-address {w['id']};
            export next-hop-self;
            neighbor 10.255.0.1 {{
                description hq-core1;
            }}
            neighbor 10.255.0.2 {{
                description hq-core2;
            }}
        }}
        group carrier {{
            type external;
            import from-carrier;
            export to-carrier;
            peer-as {w['carrier_as']};
            neighbor {w['carrier_address']} {{
                description {w['carrier']};
            }}
        }}
    }}
}}
policy-options {{
    policy-statement from-carrier {{
        then {{
            local-preference {w['preference']};
            accept;
        }}
    }}
    policy-statement next-hop-self {{
        then {{
            next-hop self;
        }}
    }}
    policy-statement to-carrier {{
        term company {{
            from {{
                protocol bgp;
                route-filter 10.0.0.0/8 orlonger;
                route-filter 100.64.0.0/10 orlonger;
                route-filter 0.0.0.0/0 exact;
            }}
            then accept;
        }}
        term others {{
            then reject;
        }}
    }}
}}
"""


# ---------------------------------------------------------------------------------------------
# FRR: the ISPs and the carriers.

FRR_HEAD = "frr version 10.4.1\nfrr defaults traditional\nhostname {name}\nservice integrated-vtysh-config\n!\n"


def frr_interfaces(interfaces: List[Tuple[str, str, str]]) -> str:
    return "".join(f"interface {port}\n description {description}\n ip address {address}\nexit\n!\n"
                   for port, description, address in interfaces)


def isp(name: str) -> str:
    if name == "isp-a":
        asn, own, interfaces = 64496, "198.51.100.0/24", [("eth1", "customer edge1", "198.51.100.0/31"),
                                                          ("eth2", "isp-b", "198.51.100.254/31"),
                                                          ("eth3", "servers", "198.51.100.129/26")]
        customer, peer, peer_as, peer_name, router_id = "198.51.100.1", "198.51.100.255", 64497, "isp-b", "198.51.100.129"
    else:
        asn, own, interfaces = 64497, "203.0.113.0/24", [("eth1", "customer edge2", "203.0.113.0/31"),
                                                         ("eth2", "isp-a", "198.51.100.255/31"),
                                                         ("eth3", "servers", "203.0.113.129/26")]
        customer, peer, peer_as, peer_name, router_id = "203.0.113.1", "198.51.100.254", 64496, "isp-a", "203.0.113.129"
    return (FRR_HEAD.format(name=name) + frr_interfaces(interfaces) + f"ip route {own} Null0\n!\n"
            f"router bgp {asn}\n bgp router-id {router_id}\n no bgp ebgp-requires-policy\n"
            f" neighbor {customer} remote-as 65000\n neighbor {customer} description customer\n"
            f" neighbor {peer} remote-as {peer_as}\n neighbor {peer} description {peer_name}\n !\n"
            f" address-family ipv4 unicast\n  network {own}\n  neighbor {customer} default-originate\n"
            f"  neighbor {customer} prefix-list CUSTOMER in\n  neighbor {customer} prefix-list DEFAULT-ONLY out\n"
            f" exit-address-family\nexit\n!\n"
            "ip prefix-list CUSTOMER seq 5 permit 192.0.2.0/24 le 25\n"
            "ip prefix-list DEFAULT-ONLY seq 5 permit 0.0.0.0/0\n!\n")


def carrier(name: str) -> str:
    if name == "carrier-a":
        asn, customers = 64500, [("eth1", "wan1", "100.64.1.0/31", "100.64.1.1", 65000),
                                 ("eth2", "br1", "100.64.1.2/31", "100.64.1.3", 65201),
                                 ("eth3", "br2", "100.64.1.4/31", "100.64.1.5", 65202)]
    else:
        asn, customers = 64501, [("eth1", "wan2", "100.64.2.0/31", "100.64.2.1", 65000),
                                 ("eth2", "br1", "100.64.2.2/31", "100.64.2.3", 65201),
                                 ("eth3", "br3", "100.64.2.4/31", "100.64.2.5", 65203)]
    text = FRR_HEAD.format(name=name) + frr_interfaces([(port, site, address) for port, site, address, _, _ in customers])
    text += f"router bgp {asn}\n bgp router-id {customers[0][2].split('/')[0]}\n no bgp ebgp-requires-policy\n"
    for _, site, _, address, site_as in customers:
        text += f" neighbor {address} remote-as {site_as}\n neighbor {address} description {site}\n"
    # The customer's VPN carries its PE-CE links too, as carriers' L3VPNs usually do.
    text += (" !\n address-family ipv4 unicast\n  redistribute connected route-map CUSTOMER-LINKS\n exit-address-family\n"
             "exit\n!\nip prefix-list CUSTOMER-LINKS seq 5 permit 100.64.0.0/10 le 32\n!\n"
             "route-map CUSTOMER-LINKS permit 10\n match ip address prefix-list CUSTOMER-LINKS\nexit\n!\n")
    return text


FRR_DAEMONS = """# FRR's daemons for the lab's ISPs and carriers: zebra and staticd always run, and BGP.
bgpd=yes
ospfd=no
ospf6d=no
ripd=no
ripngd=no
isisd=no
pimd=no
ldpd=no
nhrpd=no
eigrpd=no
babeld=no
sharpd=no
pbrd=no
bfdd=no
fabricd=no
vrrpd=no
pathd=no
vtysh_enable=yes
zebra_options="  -A 127.0.0.1 -s 90000000"
bgpd_options="   -A 127.0.0.1"
staticd_options="-A 127.0.0.1"
"""


def main() -> None:
    parser = argparse.ArgumentParser(description="Write the enterprise lab's startup configs")
    parser.add_argument("--out", type=Path, default=Path(__file__).parent / "configs",
                        help="the directory to write them to (default: configs beside this file)")
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    files: Dict[str, str] = {}
    for name in ACCESS:
        files[f"{name}.cli"] = access(name)
    for name in SPINES:
        files[f"{name}.cli"] = spine(name)
    for name in SERVER_LEAVES:
        files[f"{name}.cli"] = leaf(name)
    for name in BORDERS:
        files[f"{name}.cli"] = border(name)
    for name in BRANCHES:
        files[f"{name}.cli"] = branch(name)
    for name in CORES:
        files[f"{name}.conf"] = core(name)
    for name in EDGES:
        files[f"{name}.cfg"] = edge(name)
    for name in WANS:
        files[f"{name}.conf"] = wan(name)
    for name in ("isp-a", "isp-b"):
        files[f"{name}.frr"] = isp(name)
    for name in ("carrier-a", "carrier-b"):
        files[f"{name}.frr"] = carrier(name)
    files["frr-daemons"] = FRR_DAEMONS
    for filename, text in files.items():
        (args.out / filename).write_text(text)
    print(f"wrote {len(files)} files to {args.out}")


if __name__ == "__main__":
    main()
