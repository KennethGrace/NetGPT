"""
Tests for what NetGPT keeps of the devices' tables: the rows as kept, the digest that
tells one read from another, and how two snapshots of a table differ.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime

import pytest
from pydantic import BaseModel

from netgpt.history import (
    Changes, HistoryGap, MomentError, Snapshot, ago, change_lines, changes_in, clock, describe_changes, differences, digest,
    moment, stable,
)
from netgpt.primitives import (
    BgpSession, Interface, LldpNeighbor, NextHop, OspfInterface, OspfNeighbor, Route, SystemInfo,
)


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


def snapshot(table: str, at: float, seen: float, rows: Sequence[BaseModel] | str, device: str = "hq-core") -> Snapshot:
    """A snapshot of a table as a store gives it: its rows, or the error its device failed with."""
    if isinstance(rows, str):
        return Snapshot(device, table, at, seen, None, None, rows)
    kept = stable(table, rows)
    return Snapshot(device, table, at, seen, digest(kept), kept)


def test_a_neighbor_that_went_is_a_change_between_the_last_read_with_it_and_the_first_without() -> None:
    found, gaps = changes_in(
        [snapshot("ospf_neighbors", 0, 60, [neighbor()]), snapshot("ospf_neighbors", 90, 150, [])], since=0, longest=90
    )
    assert gaps == []
    [change] = found
    assert (change.kind, change.row, change.earliest, change.latest) == (
        "removed", "OSPF neighbor 10.0.0.2 on ethernet-1/1.0", 60, 90
    )
    assert change.says == "hq-core's OSPF neighbor 10.0.0.2 on ethernet-1/1.0 is gone; it was full"
    assert change.before is not None and change.before["state"] == "full" and change.after is None


def test_a_change_before_the_window_isnt_told_and_the_table_it_left_is_where_the_window_begins() -> None:
    snapshots = [
        snapshot("ospf_neighbors", 0, 30, [neighbor()]),
        snapshot("ospf_neighbors", 60, 90, [neighbor(state="init")]),
        snapshot("ospf_neighbors", 120, 120, [neighbor()]),
    ]
    found, _ = changes_in(snapshots, since=90, longest=90)
    assert [(change.latest, [field.field for field in change.fields], change.says) for change in found] == [
        (120, ["state"], "hq-core's OSPF neighbor 10.0.0.2 on ethernet-1/1.0 changed: state from init to full"),
    ]


def test_a_peer_as_that_changed_is_told_as_the_device_s_own_configuration() -> None:
    def session(peer_as: int, state: str) -> BgpSession:
        return BgpSession(
            device="br2", network_instance="default", peer_address="100.64.1.4", peer_as=peer_as,
            peer_router_id="100.64.1.0", state=state,
        )

    snapshots = [
        snapshot("bgp_sessions", 0, 30, [session(64500, "Established")], device="br2"),
        snapshot("bgp_sessions", 60, 60, [session(64501, "Active")], device="br2"),
    ]
    [change] = changes_in(snapshots, since=0, longest=90)[0]
    # The peer AS is what br2 expects of the peer, so the change is br2's, not the carrier's.
    assert change.says == (
        "br2's BGP session with 100.64.1.4 changed: peer_as (configured on br2) from 64500 to 64501; "
        "state from Established to Active"
    )


def test_a_device_that_couldn_t_be_read_is_a_gap_and_a_change_across_it_is_told_once() -> None:
    refused = "hq-core: connection refused"
    snapshots = [
        snapshot("ospf_neighbors", 0, 0, [neighbor()]),
        snapshot("ospf_neighbors", 30, 60, refused),
        snapshot("ospf_neighbors", 90, 90, []),
        snapshot("routes", 0, 0, [route("10.1.0.0/24")]),
        snapshot("routes", 30, 60, refused),
        snapshot("routes", 90, 90, [route("10.1.0.0/24")]),
    ]
    found, gaps = changes_in(snapshots, since=0, longest=90)
    # The neighbor went some time between the last read before the gap and the first after it.
    assert [(change.table, change.kind, change.earliest, change.latest) for change in found] == [
        ("ospf_neighbors", "removed", 0, 90)
    ]
    # One gap for the device, however many of its tables it left a hole in.
    assert gaps == [HistoryGap(device="hq-core", start=30, end=60, error=refused)]


def test_a_time_nothing_was_read_is_a_gap_even_when_nothing_changed() -> None:
    snapshots = [snapshot("ospf_neighbors", 0, 30, [neighbor()]), snapshot("ospf_neighbors", 600, 630, [neighbor(uptime=1830)])]
    found, gaps = changes_in(snapshots, since=0, longest=90)
    assert (found, gaps) == ([], [HistoryGap(device="hq-core", start=30, end=600, error=None)])


def test_a_question_s_filter_keeps_the_changes_to_the_rows_it_is_about() -> None:
    snapshots = [
        snapshot("routes", 0, 0, [route("10.1.0.0/24"), route("10.2.0.0/24")]),
        snapshot("routes", 30, 30, [route("10.1.0.0/24", metric=20), route("10.2.0.0/24", metric=20)]),
    ]
    found, _ = changes_in(snapshots, since=0, keep=lambda row: row["prefix"] == "10.2.0.0/24")
    assert [change.row for change in found] == ["ospfv2 route to 10.2.0.0/24"]


def test_each_kind_of_change_is_told_in_a_sentence() -> None:
    def ospf(authentication: str | None, keychain: str | None) -> OspfInterface:
        return OspfInterface(
            device="ops-core", network_instance="default", area="0.0.0.0", interface="ethernet-1/2.0", cost=10,
            authentication=authentication, keychain=keychain,
        )

    def interface(name: str) -> Interface:
        return Interface(device="hq-core", name=name, network_instance="default", mode="routed",
                         addresses=["10.0.0.1/31"], oper_state="up")

    snapshots = [
        snapshot("interfaces", 0, 0, [interface("ethernet-1/1.0")]),
        snapshot("interfaces", 30, 30, [interface("ethernet-1/1.0"), interface("ethernet-1/3.0")]),
        snapshot("ospf_interfaces", 0, 0, [ospf(None, None)], device="ops-core"),
        snapshot("ospf_interfaces", 30, 30, [ospf("md5", "ospf-key")], device="ops-core"),
        snapshot("routes", 0, 0, [route("10.2.0.0/24")]),
        snapshot("routes", 30, 30, [Route(device="hq-core", network_instance="default", prefix="10.2.0.0/24",
                                          protocol="ospfv2", metric=30,
                                          next_hops=[NextHop(address="10.0.0.5", interface="ethernet-1/2.0")])]),
    ]
    found, _ = changes_in(snapshots, since=0)
    assert [change.says for change in found] == [
        "hq-core's interface ethernet-1/3.0 appeared: up, 10.0.0.1/31",
        "ops-core's OSPF interface ethernet-1/2.0 changed: authentication from none to md5; keychain from none to ospf-key",
        "hq-core's ospfv2 route to 10.2.0.0/24 changed: next_hops from via 10.0.0.1 to via 10.0.0.5 on ethernet-1/2.0; "
        "metric from 10 to 30",
    ]


def test_a_device_s_uptime_counting_is_no_change_but_a_restart_or_an_upgrade_is() -> None:
    def system(booted: datetime, uptime: int, version: str = "v25.10.5") -> SystemInfo:
        return SystemInfo(device="hq-core", hostname="hq-core", model="7220 IXR-D2L", os="SR Linux", version=version,
                          booted=booted, uptime_seconds=uptime)

    started, restarted = datetime(2026, 12, 1, tzinfo=UTC), datetime(2026, 12, 12, 6, 21, 19, tzinfo=UTC)
    assert digest(stable("system", [system(started, 3600)])) == digest(stable("system", [system(started, 3630)]))
    [row] = stable("system", [system(started, 3600)])
    assert "uptime_seconds" not in row and row["booted"] == "2026-12-01T00:00:00Z"
    snapshots = [
        snapshot("system", 0, 30, [system(started, 3600)]),
        snapshot("system", 60, 60, [system(restarted, 40, version="v25.10.6")]),
    ]
    found, _ = changes_in(snapshots, since=0)
    # One row a device, so it changed rather than going and coming.
    assert [change.says for change in found] == [
        "hq-core's system changed: version from v25.10.5 to v25.10.6; booted from 2026-12-01T00:00:00Z to "
        "2026-12-12T06:21:19Z"
    ]


def test_the_model_reads_when_each_change_was_on_utc_s_clock_and_how_long_ago() -> None:
    noon = 1_798_804_800.0  # 2027-01-01 12:00:00 UTC
    found, _ = changes_in(
        [snapshot("ospf_neighbors", noon - 600, noon - 300, [neighbor()]), snapshot("ospf_neighbors", noon - 270, noon, [])],
        since=noon - 900,
    )
    assert change_lines(found, now=noon) == [
        "4 minutes ago (between 11:55:00 and 11:55:30 UTC): hq-core's OSPF neighbor 10.0.0.2 on ethernet-1/1.0 is gone; it "
        "was full."
    ]
    assert (ago(30), ago(90 * 60), ago(3 * 3600), ago(3 * 86400)) == (
        "less than a minute ago", "90 minutes ago", "3 hours ago", "3 days ago"
    )
    assert clock(noon - 86400, noon) == "2026-12-31 12:00:00"


def test_a_device_s_routes_that_changed_alike_between_two_reads_are_one_line_but_each_is_its_own_record() -> None:
    noon = 1_798_804_800.0
    before = [route("10.1.0.0/24"), route("10.2.0.0/24"), route("10.10.0.0/24"), route("10.3.0.0/24", via="10.0.0.5"),
              route("10.9.0.0/24", "static"), route("10.30.0.0/24"), route("10.31.0.0/24")]
    after = [route("10.9.0.0/24", "static"), route("10.20.0.0/24", via="10.0.0.9"), route("10.21.0.0/24", via="10.0.0.9"),
             route("10.30.0.0/24", via="10.0.0.5"), route("10.31.0.0/24", via="10.0.0.5")]
    snapshots = [
        snapshot("routes", noon - 90, noon - 60, before),
        snapshot("routes", noon - 30, noon, after),
        snapshot("routes", noon - 90, noon - 60, [route("10.1.0.0/24")], device="ops-core"),
        snapshot("routes", noon - 30, noon, [], device="ops-core"),
    ]
    found, _ = changes_in(snapshots, since=noon - 900)
    # Each route's change stays a record of its own, for a client that wants them.
    assert len(found) == 9
    lines = change_lines(found, now=noon)
    assert lines[0].startswith("less than a minute ago (between 11:59:00 and 11:59:30 UTC): hq-core's 3 ospfv2 routes")
    assert sorted(line.split(" UTC): ")[1] for line in lines) == [
        "hq-core's 2 ospfv2 routes to 10.20.0.0/24 and 10.21.0.0/24 appeared, each via 10.0.0.9.",
        "hq-core's 2 ospfv2 routes to 10.30.0.0/24 and 10.31.0.0/24 changed: next_hops from via 10.0.0.1 to via 10.0.0.5.",
        "hq-core's 3 ospfv2 routes to 10.1.0.0/24, 10.2.0.0/24, and 10.10.0.0/24 are gone; each was via 10.0.0.1.",
        # Through another next hop, or on another device, a route is told on its own.
        "hq-core's ospfv2 route to 10.3.0.0/24 is gone; it was via 10.0.0.5.",
        "ops-core's ospfv2 route to 10.1.0.0/24 is gone; it was via 10.0.0.1.",
    ]


def test_the_changes_tool_says_when_the_history_begins_and_when_nothing_changed() -> None:
    noon = 1_798_804_800.0
    told = describe_changes(Changes(minutes=60, begins=noon - 600, changes=[], gaps=[
        HistoryGap(device="hq-core", start=noon - 300, end=noon - 240, error="hq-core: connection refused"),
        HistoryGap(device="ops-core", start=noon - 300, end=noon - 240, error="hq-core: connection refused"),
    ]), now=noon)
    assert told.splitlines() == [
        "NetGPT's history of these tables begins 10 minutes ago (11:50:00 UTC): nothing before it is known.",
        "Nothing changed in these tables over the last hour.",
        "hq-core, ops-core couldn't be read from 11:55:00 to 11:56:00 UTC (hq-core: connection refused), so a change "
        "then shows as one after it.",
    ]


def test_a_moment_is_read_as_people_and_models_write_it() -> None:
    now = 1_798_804_800.0 + 3600  # 2027-01-01 13:00:00 UTC
    assert (moment(None, now), moment(" ", now), moment("now", now)) == (None, None, None)
    assert [moment(said, now) for said in ("15 minutes ago", "90s", "2 hours ago", "1 day ago")] == [
        now - 900, now - 90, now - 7200, now - 86400
    ]
    # A time on UTC's clock, as the changes give it, is today's.
    assert (moment("12:30:15", now), moment("12:30 UTC", now)) == (now - 1785, now - 1800)
    # Unless it is later today than now: then it is yesterday's.
    assert moment("23:00", now) == now - 14 * 3600
    assert {moment(said, now) for said in ("2027-01-01 12:00:00", "2027-01-01T12:00:00Z", "2027-01-01T13:00:00+01:00")} == {
        now - 3600
    }
    for unreadable in ("15", "yesterday", "25:00"):
        with pytest.raises(MomentError, match="Say how long ago"):
            moment(unreadable, now)
    with pytest.raises(MomentError, match="still to come: it is 2027-01-01 13:00:00 UTC now"):
        moment("2027-01-02 00:00:00", now)
