"""
Tests for what NetGPT keeps of the devices' tables: the rows as kept, the digest that
tells one read from another, and how two snapshots of a table differ.
"""

from __future__ import annotations

from netgpt.history import differences, digest, stable
from netgpt.primitives import LldpNeighbor, NextHop, OspfNeighbor, Route


def route(prefix: str, protocol: str = "ospfv2", via: str | list[str] = "10.0.0.1", metric: int = 10) -> Route:
    hops = [NextHop(address=address) for address in ([via] if isinstance(via, str) else via)]
    return Route(device="hq-core", network_instance="default", prefix=prefix, protocol=protocol, next_hops=hops, metric=metric)


def neighbor(state: str = "full", dead: int = 38, uptime: int = 1200) -> OspfNeighbor:
    return OspfNeighbor(
        device="hq-core", network_instance="default", area="0.0.0.0", interface="ethernet-1/1.0", router_id="10.0.0.2",
        state=state, dead_seconds=dead, uptime_seconds=uptime,
    )


def test_a_table_read_in_another_order_has_the_same_digest() -> None:
    one = [route("10.1.0.0/24"), route("10.2.0.0/24", via=["10.0.0.1", "10.0.0.5"])]
    other = [route("10.2.0.0/24", via=["10.0.0.5", "10.0.0.1"]), route("10.1.0.0/24")]
    assert digest(stable("routes", one)) == digest(stable("routes", other))
    assert digest(stable("routes", one)) != digest(stable("routes", [route("10.1.0.0/24", metric=20), one[1]]))


def test_a_neighbor_s_timers_counting_are_no_change_but_its_state_is() -> None:
    first = digest(stable("ospf_neighbors", [neighbor()]))
    assert digest(stable("ospf_neighbors", [neighbor(dead=31, uptime=1230)])) == first
    assert digest(stable("ospf_neighbors", [neighbor(state="init", uptime=0)])) != first
    [row] = stable("ospf_neighbors", [neighbor()])
    assert "uptime_seconds" not in row and "dead_seconds" not in row and row["state"] == "full"


def test_differences_name_the_routes_that_came_went_and_changed() -> None:
    before = stable("routes", [route("10.1.0.0/24"), route("10.2.0.0/24"), route("10.3.0.0/24")])
    after = stable("routes", [route("10.1.0.0/24"), route("10.2.0.0/24", via="10.0.0.5", metric=30), route("10.4.0.0/24")])
    found = differences("routes", before, after)
    assert [(change.kind, change.key["prefix"], change.fields) for change in found] == [
        ("changed", "10.2.0.0/24", ("next_hops", "metric")),
        ("removed", "10.3.0.0/24", ()),
        ("added", "10.4.0.0/24", ()),
    ]
    [changed, removed, added] = found
    assert changed.before is not None and changed.before["next_hops"][0]["address"] == "10.0.0.1"
    assert changed.after is not None and changed.after["next_hops"][0]["address"] == "10.0.0.5"
    assert (removed.after, added.before) == (None, None)


def test_two_routes_to_one_prefix_from_one_protocol_come_and_go_one_by_one() -> None:
    before = stable("routes", [route("0.0.0.0/0", "static", via="10.0.0.1"), route("0.0.0.0/0", "static", via="10.0.0.5")])
    after = stable("routes", [route("0.0.0.0/0", "static", via="10.0.0.1"), route("0.0.0.0/0", "static", via="10.0.0.9")])
    found = differences("routes", before, after)
    assert [(change.kind, (change.before or change.after or {})["next_hops"][0]["address"]) for change in found] == [
        ("removed", "10.0.0.5"),
        ("added", "10.0.0.9"),
    ]


def test_a_neighbor_heard_on_a_port_is_named_by_its_whole_row_so_another_one_there_came_and_went() -> None:
    def heard(port: str) -> list[LldpNeighbor]:
        return [LldpNeighbor(device="hq-core", interface="ethernet-1/1", neighbor="ops-core", neighbor_interface=port)]

    before, after = stable("lldp_neighbors", heard("ethernet-1/1")), stable("lldp_neighbors", heard("ethernet-1/2"))
    found = differences("lldp_neighbors", before, after)
    assert [(change.kind, change.key["neighbor_interface"]) for change in found] == [
        ("removed", "ethernet-1/1"),
        ("added", "ethernet-1/2"),
    ]


def test_a_table_that_reads_the_same_has_no_differences() -> None:
    rows = stable("ospf_neighbors", [neighbor()])
    assert differences("ospf_neighbors", rows, stable("ospf_neighbors", [neighbor(dead=12, uptime=4000)])) == []
