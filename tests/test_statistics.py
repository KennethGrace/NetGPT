"""
Tests for polling interface counters and turning them into rates. The fake platform's
counters grow by the same amount on every read, and a fake clock sets the time
between polls, so the rates are known exactly.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Sequence

import pytest

from netgpt import statistics
from netgpt.inventory import Inventory
from netgpt.platforms import PlatformError
from netgpt.primitives import CableLoss, Interface, InterfaceCounters, OspfNeighbor, QueueDrops
from netgpt.statistics import (
    LACP_PER_SECOND, RECENT_LOSS, ChartError, Packets, Poller, cable_loss, describe_chart, duration, packets, per, speed_name, step_for,
)
from netgpt.store import MemoryStore, Rate, Sample, StoreError

from fakes import CabledPlatform, FakePlatform, QueuedPlatform


class Clock:
    """The time each poll arrives, set by the test."""

    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def reading(in_octets: int, in_errors: int = 0, transitions: int = 0) -> InterfaceCounters:
    return InterfaceCounters(
        device="leaf1",
        interface="ethernet-1/1",
        oper_state="up",
        speed_bps=10**9,
        in_octets=in_octets,
        out_octets=0,
        in_packets=0,
        out_packets=0,
        in_errors=in_errors,
        out_errors=0,
        in_discards=0,
        out_discards=0,
        carrier_transitions=transitions,
    )


def poller(inventory: Inventory, clock: Clock, window: float = 3600.0) -> Poller:
    return Poller(inventory, platforms={"fake": FakePlatform}, interval=30, store=MemoryStore(window), clock=clock)


@pytest.mark.anyio
async def test_rates_come_from_the_difference_between_two_polls(inventory: Inventory, counter_reads: dict[str, int]) -> None:
    clock = Clock()
    polls = poller(inventory, clock)
    await polls.poll()
    clock.now += 30
    await polls.poll()
    items, _ = await polls.traffic(["leaf1"], minutes=15)
    [port] = items
    assert (port.interface, port.speed, port.minutes) == ("ethernet-1/1", "1G", 0.5)
    assert (port.in_mbps, port.out_mbps, port.in_percent, port.out_percent) == (10.0, 1.0, 1.0, 0.1)
    assert (port.in_errors, port.flaps) == (2, 0)


@pytest.mark.anyio
async def test_a_device_that_fails_or_cannot_be_polled_says_why_and_the_rest_still_report(
    inventory: Inventory, counter_reads: dict[str, int]
) -> None:
    clock = Clock()
    polls = poller(inventory, clock)
    await polls.poll()
    _, errors = await polls.traffic(None, minutes=15)
    # One poll is not enough for a rate.
    assert {error.device for error in errors} == {"leaf1", "leaf2", "broken", "mystery"}
    assert "No rates yet" in next(error.error for error in errors if error.device == "leaf1")
    clock.now += 30
    await polls.poll()
    items, errors = await polls.traffic(None, minutes=15)
    assert [item.device for item in items] == ["leaf1", "leaf2"]
    reasons = {error.device: error.error for error in errors}
    assert "connection refused" in reasons["broken"] and "supported platforms: fake" in reasons["mystery"]


class SlowLogin(FakePlatform):
    """leaf2 takes `slow` seconds to log in, and broken can't. Each login and each read of the counters is noted."""

    slow = 0.05
    happened: list[str] = []

    async def open(self) -> None:
        if self.device.name == "broken":
            raise PlatformError("broken: connection refused")
        if self.device.name == "leaf2":
            await asyncio.sleep(SlowLogin.slow)
        SlowLogin.happened.append(f"{self.device.name} in")

    async def interface_counters(self) -> list[InterfaceCounters]:
        SlowLogin.happened.append(f"{self.device.name} read")
        return await super().interface_counters()


@pytest.mark.anyio
async def test_every_device_is_logged_in_to_before_any_device_s_counters_are_read(
    inventory: Inventory, counter_reads: dict[str, int]
) -> None:
    SlowLogin.happened = []
    polls = Poller(inventory, platforms={"fake": SlowLogin}, interval=30, store=MemoryStore(), clock=Clock())
    started = time.monotonic()
    await polls.poll()
    # A login that fails (broken), or a device the inventory can't open (mystery), holds nobody back.
    assert time.monotonic() - started < statistics.LOGINS_AWAITED / 2
    logins, reads = SlowLogin.happened[:2], SlowLogin.happened[2:]
    assert (sorted(logins), sorted(reads)) == (["leaf1 in", "leaf2 in"], ["leaf1 read", "leaf2 read"])
    _, errors = await polls.traffic(None, minutes=15)
    assert "connection refused" in next(error.error for error in errors if error.device == "broken")


@pytest.mark.anyio
async def test_a_login_slow_to_answer_holds_the_others_back_no_longer_than_logins_are_awaited(
    inventory: Inventory, counter_reads: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    SlowLogin.happened = []
    monkeypatch.setattr(SlowLogin, "slow", 0.3)
    monkeypatch.setattr(statistics, "LOGINS_AWAITED", 0.05)
    polls = Poller(inventory, platforms={"fake": SlowLogin}, interval=30, store=MemoryStore(), clock=Clock())
    await polls.poll()
    assert SlowLogin.happened == ["leaf1 in", "leaf1 read", "leaf2 in", "leaf2 read"]


class SlowAnswer(FakePlatform):
    """leaf2 takes 6 seconds of the test's clock to answer for its counters."""

    clock: Clock

    async def interface_counters(self) -> list[InterfaceCounters]:
        if self.device.name == "leaf2":
            SlowAnswer.clock.now += 6
        return await super().interface_counters()


@pytest.mark.anyio
async def test_each_sample_keeps_how_long_its_device_took_to_answer_for_its_counters(
    inventory: Inventory, counter_reads: dict[str, int]
) -> None:
    SlowAnswer.clock = clock = Clock()
    polls = Poller(inventory, platforms={"fake": SlowAnswer}, interval=30, store=MemoryStore(), clock=clock)
    await polls.poll()
    assert [sample.took for sample in await polls.store.samples("leaf1", "ethernet-1/1", since=0)] == [0.0]
    assert [sample.took for sample in await polls.store.samples("leaf2", "ethernet-1/1", since=0)] == [6.0]


class FullStore(MemoryStore):
    """A store that can't keep anything."""

    async def _keep(self, samples: Sequence[Sample], rates: Sequence[Rate | None]) -> None:
        raise StoreError("could not extend file: No space left on device")


@pytest.mark.anyio
async def test_counters_the_store_cannot_keep_are_reported_for_each_device_and_polling_goes_on(
    inventory: Inventory, counter_reads: dict[str, int]
) -> None:
    polls = Poller(inventory, platforms={"fake": FakePlatform}, interval=30, store=FullStore(), clock=Clock())
    await polls.poll()
    await polls.poll()
    assert counter_reads["leaf1"] == 2
    _, errors = await polls.traffic(["leaf1"], minutes=15)
    assert [error.error for error in errors] == [
        "leaf1 answered, but its counters couldn't be kept: could not extend file: No space left on device"
    ]


@pytest.mark.anyio
async def test_a_queue_drop_counted_as_an_error_too_is_counted_once_as_the_queues(
    inventory: Inventory, counter_reads: dict[str, int]
) -> None:
    clock = Clock()
    polls = Poller(inventory, platforms={"fake": QueuedPlatform}, interval=30, store=MemoryStore(), clock=clock)
    for _ in range(3):
        await polls.poll()
        clock.now += 30
    [port], _ = await polls.traffic(["leaf1"], minutes=15)
    # Six packets dropped from the best-effort queue in two intervals: none failed to send.
    assert port.queue_drops == [
        QueueDrops(queue="unicast-0", forwarding_classes=["fc0"], dropped_packets=6, transmitted_packets=1994, percent=0.3)
    ]
    assert (port.out_errors, port.out_discards, port.in_errors) == (0, 0, 4)


@pytest.mark.anyio
async def test_a_platform_that_counts_queue_drops_on_their_own_keeps_its_errors_and_one_without_queues_has_none(
    inventory: Inventory, counter_reads: dict[str, int]
) -> None:
    class SeparatePlatform(QueuedPlatform):
        queue_drops_counted_in = None

    for platform, drops in ((SeparatePlatform, 6), (FakePlatform, None)):
        FakePlatform.counter_reads.clear()
        clock = Clock()
        polls = Poller(inventory, platforms={"fake": platform}, interval=30, store=MemoryStore(), clock=clock)
        for _ in range(3):
            await polls.poll()
            clock.now += 30
        [port], _ = await polls.traffic(["leaf1"], minutes=15)
        assert [drop.dropped_packets for drop in port.queue_drops] == ([drops] if drops else [])
        assert port.out_errors == (6 if drops else 0)


@pytest.mark.anyio
async def test_a_long_windows_queue_drops_are_read_from_rollups(inventory: Inventory, counter_reads: dict[str, int]) -> None:
    clock = Clock()
    polls = Poller(inventory, platforms={"fake": QueuedPlatform}, interval=30, store=MemoryStore(7 * 86400), clock=clock)
    # Six hours of polls, then a window of six hours, which is read in 5-minute steps.
    for _ in range(721):
        await polls.poll()
        clock.now += 30
    [port], _ = await polls.traffic(["leaf1"], minutes=6 * 60)
    [drops] = port.queue_drops
    # A step begins at or after the moment, so the window starts with the first whole 5 minutes in it.
    assert drops.dropped_packets == port.minutes * 2 * 3
    assert port.out_errors == 0


@pytest.mark.anyio
async def test_a_counter_that_goes_backwards_was_reset_and_that_interval_is_not_measured(inventory: Inventory) -> None:
    clock = Clock(60)
    polls = poller(inventory, clock)
    for at, octets in ((0, 9_000_000), (30, 1_000), (60, 3_751_000)):
        await polls.store.add(at, [reading(octets)])
    [summary], _ = await polls.traffic(["leaf1"], minutes=15)
    assert (summary.in_mbps, summary.peak_in_mbps, summary.minutes) == (1.0, 1.0, 0.5)


@pytest.mark.anyio
async def test_the_latest_rate_is_the_last_interval_and_the_average_peak_and_counts_cover_the_window(
    inventory: Inventory,
) -> None:
    clock = Clock(60)
    polls = poller(inventory, clock)
    await polls.store.add(0, [reading(0)])
    await polls.store.add(30, [reading(37_500_000, in_errors=5)])
    await polls.store.add(60, [reading(41_250_000, in_errors=6, transitions=2)])
    [summary], _ = await polls.traffic(["leaf1"], minutes=1)
    assert (summary.in_mbps, summary.average_in_mbps, summary.peak_in_mbps) == (1.0, 5.5, 10.0)
    assert (summary.in_errors, summary.flaps, summary.oper_state) == (6, 2, "up")
    # Asking about only the last quarter minute leaves the busy interval out.
    [recent], _ = await polls.traffic(["leaf1"], minutes=0.25)
    assert (recent.average_in_mbps, recent.peak_in_mbps, recent.in_errors) == (1.0, 1.0, 1)


@pytest.mark.anyio
async def test_polls_more_than_three_intervals_apart_are_not_measured(inventory: Inventory, counter_reads: dict[str, int]) -> None:
    clock = Clock()
    polls = poller(inventory, clock)
    await polls.poll()
    clock.now += 91
    await polls.poll()
    _, errors = await polls.traffic(["leaf1"], minutes=15)
    assert "No rates yet" in errors[0].error
    clock.now += 90
    await polls.poll()
    [port], _ = await polls.traffic(["leaf1"], minutes=15)
    assert port.minutes == 1.5


@pytest.mark.anyio
async def test_polls_slower_than_the_interval_are_measured_one_poll_apart(
    inventory: Inventory, counter_reads: dict[str, int]
) -> None:
    # leaf2 takes 6 seconds to answer, so polls every second come 6 seconds apart: each reading is still one poll after
    # the last, not a gap.
    SlowAnswer.clock = clock = Clock()
    polls = Poller(inventory, platforms={"fake": SlowAnswer}, interval=1, store=MemoryStore(), clock=clock)
    await polls.poll()
    await polls.poll()
    assert polls.longest == 18
    [port], errors = await polls.traffic(["leaf2"], minutes=1)
    assert (errors, port.minutes) == ([], 0.1)


@pytest.mark.anyio
async def test_a_long_window_is_read_in_rollups_and_its_peak_is_still_the_busiest_interval(inventory: Inventory) -> None:
    clock = Clock(6 * 3600)
    polls = poller(inventory, clock, window=7 * 24 * 3600)
    # Six hours of a poll every 30 seconds at 1 Mbit/s, but 9 Mbit/s for the half minute to the third hour.
    octets = 0
    for at in range(0, 6 * 3600 + 1, 30):
        octets += 0 if at == 0 else 9 * 3_750_000 if at == 3 * 3600 else 3_750_000
        await polls.store.add(at, [reading(octets, in_errors=at // 3600)])
    [summary], _ = await polls.traffic(["leaf1"], minutes=6 * 60)
    assert (summary.in_mbps, summary.peak_in_mbps, summary.in_errors) == (1.0, 9.0, 6)
    assert summary.average_in_mbps == pytest.approx(1 + 8 / 720, abs=0.001)
    chart = await polls.chart("Six hours", ["leaf1"], "traffic", 6 * 60)
    # 720 polls are too many points for a line; 5-minute averages are 72, and one more for the 5 minutes under way.
    assert (chart.step, len(chart.lines[0].points), chart.unit) == (300, 73, "Mbit/s")
    assert max(value for _, value in chart.lines[0].points) == pytest.approx(1 + 8 / 10)
    assert "over the last 6 hours. Each point is the average over 5 minutes." in describe_chart(chart)
    errors = await polls.chart("Errors", ["leaf1"], "errors", 6 * 60)
    assert errors.unit == "errors and discards per 5 minutes"
    assert sum(value for _, value in errors.lines[0].points) == 6


def test_a_window_is_read_poll_by_poll_until_its_lines_would_be_too_long() -> None:
    assert [step_for(seconds, 30) for seconds in (3600, 400 * 30, 400 * 30 + 1, 7 * 86400, 730 * 86400)] == [
        None, None, 300, 1800, 2 * 86400
    ]
    assert step_for(86400, 300) == None and step_for(86400, 10) == 300


def test_lengths_of_time_are_said_as_people_say_them() -> None:
    assert [duration(seconds) for seconds in (150, 900, 3600, 90 * 60, 7 * 86400)] == [
        "2.5 minutes", "15 minutes", "1 hour", "90 minutes", "7 days"
    ]
    assert [per(step) for step in (None, 300, 3600, 3 * 3600, 86400)] == ["poll", "5 minutes", "hour", "3 hours", "day"]


@pytest.mark.anyio
async def test_figures_go_back_no_further_than_the_window(inventory: Inventory, counter_reads: dict[str, int]) -> None:
    clock = Clock(0)
    polls = poller(inventory, clock, window=60)
    for at in (0, 30, 60, 90):
        clock.now = at
        await polls.poll()
    items, _ = await polls.traffic(["leaf1"], minutes=60)
    assert items[0].minutes == 1.0
    # The poll at 0 seconds is more than a window older than the last, and is forgotten.
    assert [sample.at for sample in await polls.store.samples("leaf1", "ethernet-1/1", since=0)] == [30, 60, 90]


@pytest.mark.anyio
async def test_polling_runs_in_the_background_while_anything_needs_it(inventory: Inventory, counter_reads: dict[str, int]) -> None:
    polls = Poller(inventory, platforms={"fake": FakePlatform}, interval=0.01)
    async with polls.running():
        async with polls.running():
            await asyncio.sleep(0.05)
        await asyncio.sleep(0.05)
        assert counter_reads["leaf1"] >= 3
    reads = counter_reads["leaf1"]
    await asyncio.sleep(0.05)
    assert counter_reads["leaf1"] == reads


def test_port_speeds_are_written_the_way_vendors_write_them() -> None:
    assert [speed_name(speed) for speed in (25 * 10**9, 100 * 10**6, 10**12, None)] == ["25G", "100M", "1T", None]


@pytest.mark.anyio
async def test_a_chart_draws_each_port_both_ways_in_the_metric_asked_for(inventory: Inventory, counter_reads: dict[str, int]) -> None:
    clock = Clock()
    polls = poller(inventory, clock)
    for _ in range(3):
        await polls.poll()
        clock.now += 30
    clock.now -= 30
    traffic = await polls.chart("Leaves", ["leaf1", "leaf2:ethernet-1/1"], "traffic", 15)
    assert traffic.ports == ["leaf1:ethernet-1/1", "leaf2:ethernet-1/1"] and traffic.unit == "Mbit/s"
    assert [(line.port, line.direction, line.points) for line in traffic.lines[:2]] == [
        ("leaf1:ethernet-1/1", "in", [(1030, 10.0), (1060, 10.0)]),
        ("leaf1:ethernet-1/1", "out", [(1030, 1.0), (1060, 1.0)]),
    ]
    assert [value for _, value in (await polls.chart("t", ["leaf1"], "percent", 15)).lines[0].points] == [1.0, 1.0]
    assert [value for _, value in (await polls.chart("t", ["leaf1"], "errors", 15)).lines[0].points] == [2.0, 2.0]


@pytest.mark.anyio
async def test_a_chart_of_names_nobody_polls_or_too_many_ports_is_refused(inventory: Inventory, counter_reads: dict[str, int]) -> None:
    polls = poller(inventory, Clock())
    await polls.poll()
    with pytest.raises(ChartError, match="Name a device, or one of its ports: leaf1:ethernet-1/1, leaf2:ethernet-1/1."):
        await polls.chart("t", ["leaf1:ethernet-1/9"], "traffic", 15)
    await polls.store.add(1000, [reading(0).model_copy(update={"interface": f"ethernet-1/{port}"}) for port in range(2, 8)])
    with pytest.raises(ChartError, match="That is 7 ports; a chart has room for 6"):
        await polls.chart("t", ["leaf1"], "traffic", 15)


CABLE = {("leaf1", "ethernet-1/1"): ("leaf2", "ethernet-1/1"), ("leaf2", "ethernet-1/1"): ("leaf1", "ethernet-1/1")}


@pytest.mark.anyio
async def test_packets_one_end_of_a_cable_sent_and_the_other_never_counted_are_lost_each_way(
    inventory: Inventory, counter_reads: dict[str, int]
) -> None:
    clock = Clock()
    polls = Poller(inventory, platforms={"fake": CabledPlatform}, interval=30, store=MemoryStore(), clock=clock)
    for _ in range(4):
        await polls.poll()
        clock.now += 30
    items, _ = await polls.traffic(["leaf1", "leaf2"], minutes=15, cables=CABLE)
    leaf1, leaf2 = items
    assert (leaf1.cable, leaf2.cable) == ("leaf2:ethernet-1/1", "leaf1:ethernet-1/1")
    out = leaf1.lost_out
    assert out is not None and leaf2.lost_in == out
    assert (out.sender, out.receiver, out.minutes) == ("leaf1:ethernet-1/1", "leaf2:ethernet-1/1", 1.5)
    # leaf2's 2 errors a read arrived, though its in_packets leaves them out.
    assert (out.sent, out.arrived, out.lost, out.percent) == (30_000, 29_700, 300, 1.0)
    # A second's packets at each end of the window: 10,000 sent every 30 seconds.
    assert out.margin_percent == 2.2
    back = leaf1.lost_in
    assert back is not None and leaf2.lost_out == back
    assert (back.sender, back.sent, back.arrived, back.lost, back.percent) == ("leaf2:ethernet-1/1", 30_000, 30_000, 0, 0.0)


@pytest.mark.anyio
async def test_a_port_on_no_cable_says_nothing_about_loss(inventory: Inventory, counter_reads: dict[str, int]) -> None:
    clock = Clock()
    polls = Poller(inventory, platforms={"fake": CabledPlatform}, interval=30, store=MemoryStore(), clock=clock)
    for _ in range(2):
        await polls.poll()
        clock.now += 30
    items, _ = await polls.traffic(["leaf1"], minutes=15)
    assert [(item.cable, item.lost_in, item.lost_out) for item in items] == [(None, None, None)]


def test_loss_is_counted_over_the_intervals_both_ends_measured_and_each_unbroken_runs_ends_set_the_margin() -> None:
    sent = [Packets(start, start + 30, 1_000, 0) for start in (0, 30, 60, 90)]
    # The receiver's counters reset between 30 and 60, and its answers arrived 0.2 seconds after the sender's.
    received = [Packets(start + 0.2, start + 30.2, 0, 990) for start in (0, 60, 90)]
    found = cable_loss("a:1", "b:1", sent, received)
    assert found is not None
    assert (found.sent, found.arrived, found.lost, found.percent, found.minutes) == (3_000, 2_970, 30, 1.0, 2.0)
    # Two runs, so four ends, each 1,000 packets in 30 seconds for 1.2 seconds: 160 packets of 3,000.
    assert found.margin_percent == 5.3
    # Two minutes: the whole window is recent.
    assert found.recent is None
    # A receiver whose polls fall half an interval away from the sender's is measuring other moments.
    assert cable_loss("a:1", "b:1", sent, [Packets(start + 15, start + 45, 0, 990) for start in (0, 30, 60)]) is None


def test_a_cables_last_five_minutes_are_measured_on_their_own_so_a_loss_that_stopped_isnt_read_as_going_on() -> None:
    starts = range(0, 600, 30)
    sent = [Packets(start, start + 30, 1_000, 0) for start in starts]
    # The first five minutes lost 5%, and the cable was mended.
    found = cable_loss("a:1", "b:1", sent, [Packets(start, start + 30, 0, 950 if start < 300 else 1_000) for start in starts])
    assert found is not None and found.recent is not None
    assert (found.minutes, found.lost, found.percent) == (10.0, 500, 2.5)
    assert (found.recent.minutes, found.recent.sent, found.recent.lost, found.recent.percent) == (5.0, 10_000, 0, 0.0)
    # The same cable, clean until two minutes ago: a small share of the window, and 5% now.
    found = cable_loss("a:1", "b:1", sent, [Packets(start, start + 30, 0, 950 if start >= 480 else 1_000) for start in starts])
    assert found is not None and found.recent is not None
    assert (found.lost, found.percent) == (200, 1.0)
    assert (found.recent.lost, found.recent.percent) == (200, 2.0)
    # One run, two ends, each a second of 1,000 packets in 30 seconds: 67 of 10,000.
    assert found.recent.margin_percent == 0.67
    assert f"last {RECENT_LOSS / 60:g} minutes" in (CableLoss.model_fields["recent"].description or "")


def test_a_link_carrying_only_hellos_is_never_given_less_than_a_packet_of_margin_at_each_end_of_a_run() -> None:
    # A backup link: a hello every few seconds, and one counted sent a moment before the far end's counters refreshed.
    sent = [Packets(start, start + 30, packets, 0) for start, packets in ((0, 4), (30, 4), (60, 4), (90, 3))]
    received = [Packets(start, start + 30, 0, packets) for start, packets in ((0, 4), (30, 4), (60, 3), (90, 3))]
    found = cable_loss("a:1", "b:1", sent, received)
    assert found is not None
    assert (found.sent, found.lost, found.percent) == (15, 1, 6.67)
    # A second's packets is a seventh of one, but a packet is counted whole: one at each end of the run, 2 of 15.
    assert found.margin_percent == 13


def test_a_device_slow_to_answer_widens_the_margin_by_however_long_it_could_have_been_reading() -> None:
    sent = [Packets(start, start + 30, 1_000, 0) for start in (0, 30, 60, 90)]
    quick = cable_loss("a:1", "b:1", sent, [Packets(start, start + 30, 0, 960) for start in (0, 30, 60, 90)])
    assert quick is not None and (quick.percent, quick.margin_percent) == (4.0, 1.7)
    # The receiver took 10 seconds to answer each poll, and read its counters some moment of them: at each end of the
    # run, 11 seconds of 1,000 packets in 30, 733 of 4,000, though its answers arrived when the sender's did.
    slow = [Packets(start, start + 30, 0, 960, start_took=10, end_took=10) for start in (0, 30, 60, 90)]
    found = cable_loss("a:1", "b:1", sent, slow)
    assert found is not None and (found.percent, found.margin_percent) == (4.0, 18)


def test_a_cable_between_members_of_an_aggregate_allows_a_packet_a_second_of_lacp_its_receiver_may_not_count() -> None:
    # A quiet member: LACP once a second and a few other packets, and a receiver that counts none of the LACP.
    sent = [Packets(start, start + 30, 36, 0) for start in (0, 30, 60, 90)]
    received = [Packets(start, start + 30, 0, 6) for start in (0, 30, 60, 90)]
    found = cable_loss("hq-acc1:ethernet-1/49", "hq-core1:ge-0/0/7", sent, received)
    assert found is not None and (found.lost, found.percent, found.margin_percent) == (120, 83.3, 1.7)
    # 120 seconds measured, a packet each: 122.4 of 144.
    allowed = cable_loss("hq-acc1:ethernet-1/49", "hq-core1:ge-0/0/7", sent, received, uncounted=LACP_PER_SECOND)
    assert allowed is not None and allowed.margin_percent == 85


def test_an_interval_with_a_reset_or_a_gap_isnt_counted_and_errors_are_added_where_in_packets_leaves_them_out() -> None:
    def sample(at: float, packets_in: int, errors: int = 0) -> Sample:
        counters = reading(0).model_copy(update={"in_packets": packets_in, "out_packets": packets_in, "in_errors": errors})
        return Sample(at, counters)

    samples = [sample(0, 100), sample(30, 200, 5), sample(60, 50), sample(90, 150), sample(300, 900)]
    assert packets(samples, longest=90, add_errors=True) == [Packets(0, 30, 100, 105), Packets(60, 90, 100, 100)]
    assert packets(samples, longest=90, add_errors=False) == [Packets(0, 30, 100, 100), Packets(60, 90, 100, 100)]


class RoutedPlatform(FakePlatform):
    """
    The fake platform with interfaces: a routed one in the default network instance
    and one in blue, and a bridged one in a MAC-VRF. Its OSPF can't be read yet, and
    each time it is asked, it says so.
    """

    asked_for_ospf: list[str] = []

    async def interfaces(self) -> list[Interface]:
        return [
            Interface(device=self.device.name, name="ethernet-1/49.0", network_instance="default", mode="routed"),
            Interface(device=self.device.name, name="ethernet-1/2.0", network_instance="blue", mode="routed"),
            Interface(device=self.device.name, name="ethernet-1/1.0", network_instance="mac-vrf-1", mode="bridged"),
        ]

    async def ospf_neighbors(self) -> list[OspfNeighbor]:
        RoutedPlatform.asked_for_ospf.append(self.device.name)
        return await super().ospf_neighbors()


class RefusingAfterOnePlatform(FakePlatform):
    """The fake platform, whose devices answer one poll and refuse every connection after it."""

    async def interface_counters(self) -> list[InterfaceCounters]:
        if FakePlatform.counter_reads.get(self.device.name):
            raise PlatformError(f"{self.device.name}: connection refused")
        return await super().interface_counters()


@pytest.mark.anyio
async def test_each_poll_reads_the_tables_and_the_store_keeps_each_once_while_it_reads_the_same(
    inventory: Inventory, counter_reads: dict[str, int]
) -> None:
    clock = Clock()
    polls = poller(inventory, clock)
    for _ in range(3):
        await polls.poll()
        clock.now += 30
    found = await polls.store.snapshots(0)
    # The fake platform reads LLDP, routes, and what it says about itself, and nothing else. broken's counters fail,
    # and its tables aren't read. A device's uptime grows, but it hasn't restarted, so its system is kept once.
    assert [(kept.device, kept.table, kept.at, kept.seen) for kept in found] == [
        ("leaf1", "lldp_neighbors", 1000, 1060),
        ("leaf1", "routes", 1000, 1060),
        ("leaf1", "system", 1000, 1060),
        ("leaf2", "lldp_neighbors", 1000, 1060),
        ("leaf2", "routes", 1000, 1060),
        ("leaf2", "system", 1000, 1060),
    ]
    assert counter_reads == {"leaf1": 3, "leaf2": 3}


@pytest.mark.anyio
async def test_routes_are_read_for_each_network_instance_a_routed_interface_is_in(
    inventory: Inventory, counter_reads: dict[str, int]
) -> None:
    polls = Poller(inventory, platforms={"fake": RoutedPlatform}, interval=30, clock=Clock())
    await polls.poll()
    [routes] = await polls.store.snapshots(0, devices=["leaf1"], tables=["routes"])
    assert sorted({row["network_instance"] for row in routes.rows or []}) == ["blue", "default"]


@pytest.mark.anyio
async def test_a_table_the_platform_can_t_read_isn_t_kept_or_asked_for_again(
    inventory: Inventory, counter_reads: dict[str, int]
) -> None:
    RoutedPlatform.asked_for_ospf = []
    clock = Clock()
    polls = Poller(inventory, platforms={"fake": RoutedPlatform}, interval=30, clock=clock)
    for _ in range(2):
        await polls.poll()
        clock.now += 30
    assert RoutedPlatform.asked_for_ospf == ["leaf1", "leaf2"]
    assert {kept.table for kept in await polls.store.snapshots(0)} == {"lldp_neighbors", "interfaces", "routes", "system"}


@pytest.mark.anyio
async def test_a_device_that_can_t_be_reached_leaves_a_gap_in_the_tables_it_answered_before(
    inventory: Inventory, counter_reads: dict[str, int]
) -> None:
    clock = Clock()
    polls = Poller(inventory, platforms={"fake": RefusingAfterOnePlatform}, interval=30, clock=clock)
    for _ in range(2):
        await polls.poll()
        clock.now += 30
    found = await polls.store.snapshots(0, devices=["leaf1"])
    assert [(kept.table, kept.at, kept.error) for kept in found] == [
        ("lldp_neighbors", 1000, None),
        ("lldp_neighbors", 1030, "leaf1: connection refused"),
        ("routes", 1000, None),
        ("routes", 1030, "leaf1: connection refused"),
        ("system", 1000, None),
        ("system", 1030, "leaf1: connection refused"),
    ]


@pytest.mark.anyio
async def test_a_poller_without_history_reads_no_tables(
    inventory: Inventory, counter_reads: dict[str, int], table_reads: list[tuple[str, str]]
) -> None:
    polls = Poller(inventory, platforms={"fake": FakePlatform}, interval=30, clock=Clock(), history=False)
    await polls.poll()
    assert (table_reads, await polls.store.snapshots(0), counter_reads) == ([], [], {"leaf1": 1, "leaf2": 1})
