"""
Tests for what NetGPT says happened on the network: ports going down, flapping, busy,
or counting errors; cables losing packets; adjacencies lost; and devices unreachable
or restarted, each between the readings that showed it.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime

import httpx
import pytest
from pydantic import BaseModel

from fakes import CabledPlatform, ChangingPlatform, FakePlatform
from netgpt.api import build_api
from netgpt.engine import Engine, RequestError
from netgpt.events import (
    APART, Event, adjacencies, event_lines, loss_events, port_events, restarts, table_events, unreachable,
)
from netgpt.history import Snapshot, digest, stable
from netgpt.inventory import Inventory, InventoryError
from netgpt.primitives import BgpSession, InterfaceCounters, Interface, OspfNeighbor, SystemInfo
from netgpt.statistics import Packets, Poller
from netgpt.store import Sample
from schemas import check

TOKEN = "NotARealToken-events"
LONGEST = 90.0


def sample(
    at: float, state: str = "up", in_octets: int = 0, in_errors: int = 0, out_errors: int = 0, transitions: int = 0,
    speed: int | None = 10**9,
) -> Sample:
    return Sample(at, InterfaceCounters(
        device="hq-core", interface="ethernet-1/1", oper_state=state, speed_bps=speed, in_octets=in_octets, out_octets=0,
        in_packets=0, out_packets=0, in_errors=in_errors, out_errors=out_errors, in_discards=0, out_discards=0,
        carrier_transitions=transitions,
    ))


def polls(count: int, **fields: Sequence[int | str]) -> list[Sample]:
    """A port's samples every 30 seconds from 0, each field given poll by poll."""
    return [sample(30.0 * index, **{name: values[index] for name, values in fields.items()}) for index in range(count)]  # type: ignore[arg-type]


def of(events: list[Event], kind: str) -> list[Event]:
    return [event for event in events if event.kind == kind]


def snapshot(table: str, at: float, seen: float, rows: Sequence[BaseModel] | str, device: str = "hq-core") -> Snapshot:
    """A snapshot of a table as a store gives it: its rows, or the error its device failed with."""
    if isinstance(rows, str):
        return Snapshot(device, table, at, seen, None, None, rows)
    kept = stable(table, rows)
    return Snapshot(device, table, at, seen, digest(kept), kept)


def neighbor(state: str = "full") -> OspfNeighbor:
    return OspfNeighbor(
        device="hq-core", network_instance="default", area="0.0.0.0", interface="ethernet-1/1.0", router_id="10.0.0.2",
        state=state,
    )


def system(booted: datetime, version: str = "v25.10.5") -> SystemInfo:
    return SystemInfo(device="hq-core", hostname="hq-core", os="SR Linux", version=version, booted=booted)


# ── ports ───────────────────────────────────────────────────────────────────
def test_a_port_went_down_between_its_last_read_up_and_its_first_read_down_until_it_read_up_again() -> None:
    samples = polls(5, state=["up", "up", "down", "down", "up"])
    [event] = port_events("hq-core", "ethernet-1/1", samples, since=-1, now=120, longest=LONGEST)
    assert (event.kind, event.earliest, event.began, event.ended) == ("port_down", 30, 60, 120)
    assert event.says == "hq-core's ethernet-1/1 went down, and came back up"
    [still] = port_events("hq-core", "ethernet-1/1", samples[:4], since=-1, now=90, longest=LONGEST)
    assert still.ended is None and still.says == "hq-core's ethernet-1/1 went down, and is still down"


def test_a_port_down_from_the_first_reading_is_not_an_event_since_it_may_be_one_nobody_uses() -> None:
    assert port_events("hq-core", "ethernet-1/1", polls(4, state=["down"] * 4), since=-1, now=90, longest=LONGEST) == []


def test_a_link_that_went_down_and_back_between_two_polls_read_up_flapped() -> None:
    samples = polls(5, transitions=[0, 0, 2, 2, 2])
    [event] = port_events("hq-core", "ethernet-1/1", samples, since=-1, now=120, longest=LONGEST)
    assert (event.kind, event.earliest, event.began) == ("flapped", 30, 60)
    # It flapped a minute ago: within APART, so it may flap again.
    assert event.ended is None
    [over] = port_events("hq-core", "ethernet-1/1", samples, since=-1, now=60 + APART + 1, longest=LONGEST)
    assert over.ended == 90 and "2 link changes in 1 poll" in over.says


def test_flaps_further_apart_than_apart_are_two_events() -> None:
    count = int(2 * APART / 30) + 4
    transitions = [0] * 2 + [2] * (count - 2)
    transitions[-1] = 4
    events = port_events("hq-core", "ethernet-1/1", polls(count, transitions=transitions), since=-1, now=30.0 * count, longest=LONGEST)
    assert [event.began for event in of(events, "flapped")] == [60, 30.0 * (count - 1)]


def test_a_port_carrying_more_than_80_percent_of_its_speed_one_way_was_busy_until_a_poll_read_it_under() -> None:
    # 900 Mbit/s on a 1G port, over the polls ending at 60 and 90.
    octets = [0, 0, 3_375_000_000, 6_750_000_000, 6_750_000_000]
    [event] = port_events("hq-core", "ethernet-1/1", polls(5, in_octets=octets), since=-1, now=120, longest=LONGEST)
    assert (event.kind, event.direction, event.earliest, event.began, event.ended) == ("busy", "in", 30, 60, 120)
    assert event.says == "hq-core's ethernet-1/1 was busier than 80% of its 1G arriving: at most 90%"
    unknown = [sample(30.0 * index, in_octets=octets[index], speed=None) for index in range(5)]
    assert port_events("hq-core", "ethernet-1/1", unknown, since=-1, now=120, longest=LONGEST) == []


def test_errors_in_one_poll_are_a_blip_and_errors_in_two_polls_not_long_apart_are_an_event() -> None:
    blip = polls(5, in_errors=[0, 0, 5, 5, 5])
    assert port_events("hq-core", "ethernet-1/1", blip, since=-1, now=120, longest=LONGEST) == []
    twice = polls(5, in_errors=[0, 3, 3, 7, 7])
    [event] = port_events("hq-core", "ethernet-1/1", twice, since=-1, now=120, longest=LONGEST)
    assert (event.kind, event.direction, event.began, event.ended) == ("errors", "in", 30, None)
    # The first poll in the window counted some, so they may have begun before it.
    assert event.earliest is None
    # A run goes on until 5 minutes pass without errors, so it says when they were last counted.
    assert event.says == "hq-core's ethernet-1/1 counted 7 input errors in 2 polls, the last of them less than a minute ago"
    # Then none for nearly 5 minutes: the run goes on, and says it hasn't counted any lately.
    quiet = polls(13, in_errors=[0, 3, 3, 7] + [7] * 9)
    [later] = port_events("hq-core", "ethernet-1/1", quiet, since=-1, now=375, longest=LONGEST)
    assert later.ended is None and later.says.endswith(" in 2 polls, the last of them 5 minutes ago")


def test_input_errors_say_what_else_the_platform_counts_among_them_where_that_is_known() -> None:
    twice = polls(5, in_errors=[0, 3, 3, 7, 7])
    include = "the packets it had no route for"
    [event] = port_events("hq-core", "ethernet-1/1", twice, since=-1, now=120, longest=LONGEST, include=include)
    assert event.says == (
        "hq-core's ethernet-1/1 counted 7 input errors in 2 polls, the last of them less than a minute ago; hq-core "
        "counts the packets it had no route for among its input errors, not only damaged packets"
    )
    sent = polls(5, out_errors=[0, 3, 3, 7, 7])
    [out] = port_events("hq-core", "ethernet-1/1", sent, since=-1, now=120, longest=LONGEST, include=include)
    assert out.says == "hq-core's ethernet-1/1 counted 7 output errors in 2 polls, the last of them less than a minute ago"


def test_output_errors_that_are_the_queues_drops_are_not_errors() -> None:
    samples = polls(4, out_errors=[0, 3, 6, 9])
    dropped = {30.0: 3, 60.0: 3, 90.0: 3}
    assert port_events("hq-core", "ethernet-1/1", samples, since=-1, now=90, longest=LONGEST, dropped=dropped) == []
    [event] = port_events("hq-core", "ethernet-1/1", samples, since=-1, now=90, longest=LONGEST)
    assert (event.kind, event.direction) == ("errors", "out")


# ── cables ──────────────────────────────────────────────────────────────────
def test_a_cable_loses_from_the_poll_whose_last_five_minutes_lost_more_than_the_margin_until_one_whose_did_not() -> None:
    # 10,000 packets a poll, and 5% of them lost in the six polls ending 390 to 540.
    sent = [Packets(30.0 * index, 30.0 * (index + 1), 10_000, 0) for index in range(30)]
    received = [Packets(30.0 * index, 30.0 * (index + 1), 0, 9_500 if 12 <= index <= 17 else 10_000) for index in range(30)]
    [event] = loss_events(("hq-core", "ethernet-1/1"), ("ops-core", "ethernet-1/1"), sent, received, now=900)
    # One lossy poll in five minutes is 0.5% against a margin of 0.67%; two are 1%.
    assert (event.kind, event.earliest, event.began) == ("loss", 390, 420)
    # The last five minutes held two lossy polls up to the one ending at 780.
    assert event.ended == 810
    assert (event.device, event.interface, event.direction, event.far_end) == ("hq-core", "ethernet-1/1", "out", "ops-core:ethernet-1/1")
    assert "up to 3% lost" in event.says
    whole = [Packets(one.start, one.end, 0, 10_000) for one in received]
    assert loss_events(("hq-core", "ethernet-1/1"), ("ops-core", "ethernet-1/1"), sent, whole, now=900) == []


def test_packets_counted_lost_at_one_poll_and_arriving_at_the_next_were_counters_read_apart_not_loss() -> None:
    sent = [Packets(30.0 * index, 30.0 * (index + 1), 10_000, 0) for index in range(20)]
    # The receiver counted 1,000 packets a poll late: past the margin at the poll ending 300, and under it at 330.
    late = {9: 9_000, 10: 11_000}
    received = [Packets(one.start, one.end, 0, late.get(index, 10_000)) for index, one in enumerate(sent)]
    assert loss_events(("hq-core", "ethernet-1/1"), ("ops-core", "ethernet-1/1"), sent, received, now=600) == []


# ── the tables ──────────────────────────────────────────────────────────────
def test_an_adjacency_that_left_full_is_an_event_until_it_is_full_again() -> None:
    series = [
        snapshot("ospf_neighbors", 0, 60, [neighbor()]),
        snapshot("ospf_neighbors", 90, 150, []),
        snapshot("ospf_neighbors", 180, 240, [neighbor()]),
    ]
    [event] = adjacencies("hq-core", "ospf_neighbors", series, since=-1, now=240)
    assert (event.kind, event.interface, event.earliest, event.began, event.ended) == ("adjacency_down", "ethernet-1/1.0", 60, 90, 180)
    assert event.says == "hq-core's OSPF neighbor 10.0.0.2 on ethernet-1/1.0 was full, then gone, until it was full again"
    stuck = [snapshot("ospf_neighbors", 0, 60, [neighbor()]), snapshot("ospf_neighbors", 90, 150, [neighbor("exstart")])]
    [event] = adjacencies("hq-core", "ospf_neighbors", stuck, since=-1, now=150)
    assert event.ended is None and event.says.endswith("was full, then exstart")


def test_an_adjacency_never_full_is_no_event_and_a_failed_read_is_a_gap_not_a_loss() -> None:
    never = [snapshot("ospf_neighbors", 0, 60, [neighbor("init")]), snapshot("ospf_neighbors", 90, 150, [])]
    assert adjacencies("hq-core", "ospf_neighbors", never, since=-1, now=150) == []
    gap = [
        snapshot("ospf_neighbors", 0, 60, [neighbor()]),
        snapshot("ospf_neighbors", 90, 150, "hq-core: connection refused"),
        snapshot("ospf_neighbors", 180, 240, [neighbor()]),
    ]
    assert adjacencies("hq-core", "ospf_neighbors", gap, since=-1, now=240) == []


def test_a_bgp_session_that_left_established_is_an_adjacency_lost() -> None:
    def session(state: str) -> BgpSession:
        return BgpSession(device="hq-core", network_instance="default", peer_address="192.0.2.1", state=state)

    series = [snapshot("bgp_sessions", 0, 60, [session("Established")]), snapshot("bgp_sessions", 90, 150, [session("Active")])]
    [event] = adjacencies("hq-core", "bgp_sessions", series, since=-1, now=150)
    assert event.subject == "BGP session with 192.0.2.1" and event.says.endswith("was established, then Active")


def test_a_device_whose_every_table_failed_at_once_was_unreachable_until_it_answered_again() -> None:
    error = "hq-core: TimeoutError: no answer"
    up = Interface(device="hq-core", name="ethernet-1/1.0", mode="routed", oper_state="up")
    tables = {
        "system": [snapshot("system", 0, 60, [system(datetime(2026, 12, 1, tzinfo=UTC))]), snapshot("system", 90, 150, error),
                   snapshot("system", 180, 240, [system(datetime(2026, 12, 1, tzinfo=UTC))])],
        "interfaces": [snapshot("interfaces", 0, 60, [up]), snapshot("interfaces", 90, 150, error),
                       snapshot("interfaces", 180, 240, [up])],
    }
    [event] = unreachable("hq-core", tables, now=240)
    assert (event.kind, event.earliest, event.began, event.ended) == ("unreachable", 60, 90, 180)
    # While it goes on, it says the error, which ends the sentence once though the error ends in a period of its own.
    timeout = "hq-core: no NETCONF reply within 60 seconds."
    going = {table: series[:1] + [snapshot(table, 90, 150, timeout)] for table, series in tables.items()}
    [still] = unreachable("hq-core", going, now=150)
    assert event_lines([still], now=150) == [
        "Going on, began 1 minute ago, between 00:01:00 and 00:01:30 UTC: hq-core couldn't be read: hq-core: no NETCONF "
        "reply within 60 seconds."
    ]
    # One table that fails on its own is that table's error, not the device's.
    alone = {"system": tables["system"][:1], "interfaces": tables["interfaces"][:1] + [snapshot("interfaces", 90, 150, "LLDP is off")]}
    assert unreachable("hq-core", alone, now=150) == []


def test_a_device_that_says_it_started_later_restarted() -> None:
    before, after = datetime(2026, 12, 1, tzinfo=UTC), datetime(2026, 12, 12, 23, 1, 10, tzinfo=UTC)
    series = [snapshot("system", 0, 60, [system(before)]), snapshot("system", 90, 150, [system(after, "v25.10.6")])]
    [event] = restarts("hq-core", series, since=-1, now=150)
    assert (event.kind, event.earliest, event.began, event.ended) == ("restarted", 60, 90, 90)
    assert event.says == (
        "hq-core restarted: it says it started at 2026-12-12 23:01:10 UTC, and its software went from SR Linux v25.10.5 "
        "to SR Linux v25.10.6"
    )
    # A start worked out from an uptime can move a second between reads.
    nudged = [snapshot("system", 0, 60, [system(before)]), snapshot("system", 90, 150, [system(before.replace(second=2))])]
    assert table_events(nudged, since=-1, now=150) == []


# ── what the model reads first ─────────────────────────────────────────────
def on_the_13th(time: str) -> float:
    """A moment on 2026-12-13, on UTC's clock."""
    hours, minutes, seconds = (int(part) for part in time.split(":"))
    return datetime(2026, 12, 13, hours, minutes, seconds, tzinfo=UTC).timestamp()


def told(kind: str, says: str, earliest: str | None, began: str, ended: str | None = None) -> Event:
    return Event(
        kind=kind, device="hq-core", interface=None, direction=None, far_end=None, subject=says,  # type: ignore[arg-type]
        earliest=None if earliest is None else on_the_13th(earliest), began=on_the_13th(began),
        ended=None if ended is None else on_the_13th(ended), says=says, evidence=[],
    )


def test_the_model_reads_what_goes_on_the_earliest_begun_first_then_what_was_over_in_the_last_15_minutes() -> None:
    lost = "ops-core's OSPF neighbor 10.0.0.4 on ethernet-1/3.0 was full, then gone"
    errors = "hq-core's ethernet-1/10 counted 767 input errors in 5 polls"
    loss = "hq-core:ethernet-1/20 counted fewer packets arriving than branch:ethernet-1/1 sent: at most 2.88%"
    restarted = "branch restarted: it says it started at 2026-12-13 18:33:05 UTC"
    events = [
        told("adjacency_down", lost, "18:37:25", "18:37:55"),
        told("errors", errors, None, "18:20:00"),
        told("loss", loss, "18:30:24", "18:30:54", "18:36:54"),
        # Over more than 15 minutes ago, so left out.
        told("port_down", "hq-core's ethernet-1/2 went down, and came back up", "18:10:00", "18:10:30", "18:24:59"),
        told("restarted", restarted, "18:32:50", "18:33:20", "18:33:20"),
    ]
    assert event_lines(events, now=on_the_13th("18:40:00")) == [
        f"Going on, began before 18:20:00 UTC, the earliest reading NetGPT looked at: {errors}.",
        f"Going on, began 2 minutes ago, between 18:37:25 and 18:37:55 UTC: {lost}.",
        f"7 minutes ago, between 18:32:50 and 18:33:20 UTC: {restarted}.",
        f"Ended 3 minutes ago, by 18:36:54 UTC (it began 9 minutes ago, between 18:30:24 and 18:30:54 UTC): {loss}.",
    ]
    assert event_lines([], now=on_the_13th("18:40:00")) == []


@pytest.mark.anyio
async def test_the_list_of_devices_opens_with_what_goes_on_and_keeps_what_ended_for_15_minutes(
    inventory: Inventory, counter_reads: dict[str, int]
) -> None:
    ChangingPlatform.changed = False
    now = [1000.0]
    poller = Poller(inventory, platforms={"fake": ChangingPlatform}, interval=30, clock=lambda: now[0])
    await poller.poll()
    ChangingPlatform.changed, now[0] = True, 1030.0
    await poller.poll()
    engine = Engine(inventory, platforms={"fake": ChangingPlatform}, statistics=poller)

    async def ospf() -> list[str]:
        # The fake ports count input errors on every read too, which are events of their own.
        return [line for line in (await engine.described()).events if "OSPF" in line]

    [going] = await ospf()
    assert going.startswith("Going on, began less than a minute ago, between 00:16:40 and 00:17:10 UTC: leaf1's ")
    ChangingPlatform.changed, now[0] = False, 1060.0
    await poller.poll()
    [ended] = await ospf()
    assert ended.startswith("Ended less than a minute ago, by 00:17:40 UTC (it began less than a minute ago, between ")
    # The past answers as it was, with no events: they are now's.
    assert (await engine.at("00:17:10").described()).events == []
    now[0] = 1060.0 + 15 * 60 + 1
    assert await ospf() == []
    assert (await Engine(inventory, platforms={"fake": ChangingPlatform}).described()).events == []


class NoRoutePlatform(CabledPlatform):
    """The cabled platform, counting the packets it has no route for among its input errors, as SR Linux does."""

    in_errors_include = "the packets it had no route for"


@pytest.mark.anyio
async def test_the_list_of_devices_says_where_input_errors_may_be_packets_with_no_route(
    inventory: Inventory, counter_reads: dict[str, int]
) -> None:
    now = [1000.0]
    for platform, noted in ((CabledPlatform, False), (NoRoutePlatform, True)):
        counter_reads.clear()
        poller = Poller(inventory, platforms={"fake": platform}, interval=30, clock=lambda: now[0])
        for _ in range(10):
            await poller.poll()
            now[0] += 30
        events = (await Engine(inventory, platforms={"fake": platform}, statistics=poller).described()).events
        [errors] = [line for line in events if "input errors" in line]
        [loss] = [line for line in events if "fewer packets arriving" in line]
        assert errors.startswith("Going on, ") and loss.startswith("Going on, ")
        assert ("leaf2 counts the packets it had no route for among its input errors" in errors) is noted


# ── through the engine and the API ─────────────────────────────────────────
@pytest.mark.anyio
async def test_the_engine_finds_a_lost_adjacency_and_a_lossy_cable_and_narrows_them_to_the_devices_asked_for(
    inventory: Inventory, counter_reads: dict[str, int]
) -> None:
    ChangingPlatform.changed = False
    now = [1000.0]
    poller = Poller(inventory, platforms={"fake": ChangingPlatform}, interval=30, clock=lambda: now[0])
    await poller.poll()
    ChangingPlatform.changed, now[0] = True, 1030.0
    await poller.poll()
    engine = Engine(inventory, platforms={"fake": ChangingPlatform}, statistics=poller)
    found = await engine.events()
    [lost] = of(found.events, "adjacency_down")
    assert (lost.device, lost.earliest, lost.began, lost.ended) == ("leaf1", 1000, 1030, None)
    assert of((await engine.events(["leaf2"])).events, "adjacency_down") == []
    with pytest.raises(InventoryError):
        await engine.events(["nowhere"])
    with pytest.raises(RequestError):
        await engine.events(minutes=0)

    # leaf1 loses 1% of what it sends leaf2: seven polls of it are more than the margin of five minutes' polls.
    cabled = Poller(inventory, platforms={"fake": CabledPlatform}, interval=30, clock=lambda: now[0])
    for _ in range(10):
        await cabled.poll()
        now[0] += 30
    events = (await Engine(inventory, platforms={"fake": CabledPlatform}, statistics=cabled).events(["leaf2"])).events
    [loss] = of(events, "loss")
    assert (loss.device, loss.far_end, loss.ended) == ("leaf1", "leaf2:ethernet-1/1", None)


@pytest.mark.anyio
async def test_events_are_an_api_route_while_the_engine_polls(inventory: Inventory, counter_reads: dict[str, int]) -> None:
    ChangingPlatform.changed = False
    now = [1000.0]
    poller = Poller(inventory, platforms={"fake": ChangingPlatform}, interval=30, clock=lambda: now[0])
    await poller.poll()
    ChangingPlatform.changed, now[0] = True, 1030.0
    await poller.poll()
    polled = build_api(Engine(inventory, platforms={"fake": ChangingPlatform}, statistics=poller), TOKEN)
    unpolled = build_api(Engine(inventory, platforms={"fake": FakePlatform}), TOKEN)
    headers = {"Authorization": f"Bearer {TOKEN}"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=polled), base_url="http://netgpt.test", headers=headers) as client:
        found = await client.get("/events", params={"device": "leaf1", "minutes": 10})
        refused = await client.get("/events", params={"minutes": 10, "since": "yesterday"})
    assert found.status_code == 200, found.text
    check("Events", found.json())
    assert [event["kind"] for event in found.json()["events"]] == ["adjacency_down"]
    assert refused.status_code == 400
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=unpolled), base_url="http://netgpt.test", headers=headers) as client:
        assert (await client.get("/events")).status_code == 404
