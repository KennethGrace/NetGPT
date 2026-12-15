"""
The statistics module polls every device's interface counters on an interval and
turns them into rates: bits per second each way, a share of the port's speed, and
the errors, discards, and link flaps counted between polls. Where a platform reads
them, each port's output queues are polled with it, so traffic can say which queue
dropped packets for lack of room. Where two polled ports share a cable, what one
counted sending beside what the other counted arriving says what the cable lost,
which neither end counts as an error.

Counters only grow, so a rate is the difference between two readings over the time
between them. A counter that goes backwards was reset (the device restarted, or
someone cleared it), and that interval isn't measured. The samples are kept in a
store (netgpt.store), which works out each interval's rate as it arrives: in memory
for a window, unless the poller is given another. A window too long to read poll by
poll is read from the store's rollups, in the shortest step that keeps a chart's
line to a few hundred points.

A Chart is a few ports' rates over time, which the web page draws in the
conversation and keeps asking for again as the poller takes new samples.

Each poll reads the devices' tables too (netgpt.history), over the counters'
connection, and the store keeps each table again whenever it reads differently, so
NetGPT can say what changed and when.
"""

from __future__ import annotations

import asyncio
import bisect
import contextlib
import itertools
import logging
import re
import time
from collections import deque
from collections.abc import AsyncIterator, Callable, Collection, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, Field

from netgpt.history import HISTORY, Changes, Row, changes_in, duration
from netgpt.inventory import Inventory, InventoryError
from netgpt.platforms import PLATFORMS, Platform, PlatformError, UnsupportedError, connect
from netgpt.primitives import CableLoss, DeviceError, InterfaceTraffic, QueueDrops, RecentLoss
from netgpt.store import (
    MemoryStore, QueueRate, Rate, Sample, Store, StoreError, combine, combine_queues, differences, measurable,
)

logger = logging.getLogger("netgpt")

DEFAULT_INTERVAL = 30.0
# The second poll comes this soon after the first, so there are rates within seconds of starting.
FIRST_INTERVAL = 5.0
# A poll logs in to every device before reading any device's counters, so a cable's two ends are read together. A
# login slow to answer holds the others back this many seconds at most; that device's counters are read once it is in.
LOGINS_AWAITED = 10.0
# Two readings more than this many intervals apart aren't measured: polls were missed, or nothing was polling.
LONGEST_GAP = 3
# A window is read poll by poll while that is at most this many points a line, and from rollups past it, in the
# shortest of these steps (seconds) that keeps to it.
MOST_POINTS = 400
STEPS = (300, 900, 1800, 3600, 3 * 3600, 6 * 3600, 12 * 3600, 24 * 3600, 48 * 3600)

Metric = Literal["traffic", "percent", "errors"]
UNITS: dict[str, str] = {"traffic": "Mbit/s", "percent": "% of port speed", "errors": "errors and discards per {step}"}
# The page has six colors for ports, each port's in and out drawn in one of them.
MAX_CHART_PORTS = 6
# Each device refreshes its counters on a clock of its own (SR Linux about once a second, on the WAN lab's IXR-D2Ls),
# so two devices' counters read together can be up to this many seconds apart, besides the moments their answers arrived.
COUNTER_LAG = 1.0
# A member of an aggregate sends LACP on it, at most once a second (its fast rate), and some receivers don't count the
# LACP that arrives (a vJunos-switch doesn't): on a quiet member, most of what it carries. A cable between members
# allows it, over every second measured.
LACP_PER_SECOND = 1.0
# A cable's loss over a long window doesn't say when it happened, so its last minutes are measured on their own too:
# the page's window, so the map and the model see the same loss now.
RECENT_LOSS = 300.0


class ChartError(ValueError):
    """A chart asked for ports that NetGPT doesn't poll; the message names the ones it does."""


class ChartLine(BaseModel):
    """One line on a chart: one port's traffic, utilization, or errors, one way."""

    port: str = Field(description="The device and port, as device:port.")
    direction: Literal["in", "out"]
    points: list[tuple[float, float]] = Field(
        description="(time, value) at the end of each interval between polls; time in seconds since the epoch."
    )


class Chart(BaseModel):
    """A few ports' rates over the last minutes, for the page to draw and keep up to date."""

    title: str
    metric: Metric
    unit: str
    minutes: float
    interval: float = Field(description="Seconds between polls: how often the chart has something new.")
    step: int | None = Field(
        None, description="Seconds each point covers when the window is read from rollups; none when each is one poll's."
    )
    ports: list[str] = Field(description="The ports charted, as device:port, in the order they are colored.")
    lines: list[ChartLine]


class Traffic(BaseModel):
    """Every polled port's latest traffic and recent errors, which the page's map asks for again every poll."""

    interval: float = Field(description="Seconds between polls: how often there is something new.")
    minutes: float = Field(description="How far back the errors, discards, flaps, and averages go.")
    ports: list[InterfaceTraffic]
    errors: list[DeviceError] = Field(default_factory=list, description="The devices whose counters couldn't be read, and why.")


def speed_name(bps: int | None) -> str | None:
    """Write a port speed the way vendors do: 25G, 100M."""
    if not bps:
        return None
    for unit, size in (("T", 10**12), ("G", 10**9), ("M", 10**6)):
        if bps >= size and bps % size == 0:
            return f"{bps // size}{unit}"
    return f"{bps}bps"


def per(step: int | None) -> str:
    """What one point covers: a poll, 5 minutes, an hour."""
    if step is None:
        return "poll"
    return duration(step).removeprefix("1 ")


def poll_by_poll(interval: float) -> float:
    """The longest window, in seconds, read poll by poll at an interval."""
    return MOST_POINTS * interval


def step_for(seconds: float, interval: float) -> int | None:
    """The step a window is read in: none (poll by poll) while it fits MOST_POINTS, or else the shortest that does."""
    if seconds <= poll_by_poll(interval):
        return None
    return next((step for step in STEPS if seconds / step <= MOST_POINTS), STEPS[-1])


def significant(value: float, figures: int = 3) -> float:
    """A value to a few significant figures, so a small share stays readable: 0.000237, not 0.0."""
    return float(f"{value:.{figures}g}")


@dataclass(frozen=True)
class Packets:
    """
    What one port counted sending, and arriving, between two polls: from the reading
    that arrived at start to the one that arrived at end, each read at most start_took
    and end_took seconds before it arrived (how long the device took to answer).
    """

    start: float
    end: float
    sent: int
    arrived: int
    start_took: float = 0.0
    end_took: float = 0.0


def packets(samples: Sequence[Sample], longest: float, add_errors: bool) -> list[Packets]:
    """
    Each interval between a port's samples, oldest first, with the packets it counted
    sending and arriving: those with errors included, added to in_packets if the
    platform leaves them out (add_errors). An interval with a reset, or longer than
    longest, isn't measured.
    """
    found = []
    for earlier, later in itertools.pairwise(samples):
        grew = differences(earlier.counters, later.counters, ("in_packets", "out_packets", "in_errors"))
        if grew is None or not measurable(later.at - earlier.at, longest):
            continue
        arrived = grew["in_packets"] + (grew["in_errors"] if add_errors else 0)
        found.append(Packets(start=earlier.at, end=later.at, sent=grew["out_packets"], arrived=arrived,
                             start_took=earlier.took, end_took=later.took))
    return found


def cable_loss(
    sender: str,
    receiver: str,
    sent: Sequence[Packets],
    received: Sequence[Packets],
    recent: float = RECENT_LOSS,
    uncounted: float = 0.0,
) -> CableLoss | None:
    """
    What one end of a cable sent beside what the other counted arriving, over the
    intervals both measured from the same polls, or None if there are none. When the
    intervals reach further back than recent seconds, the last of them are measured
    on their own too, so a loss that has stopped isn't read as one going on now.

    Within an unbroken run of intervals, packets counted at one end a moment before
    the other cancel out, so only the run's two ends can be off: by what the sender
    sent in COUNTER_LAG, and in as long as the two devices' readings can have been
    apart (the moments between their answers, and however long each took to answer),
    and never by less than a packet, since a packet is counted whole on either side
    of a refresh. Packets the receiver may leave uncounted, so many a second (an
    aggregate member's LACP), count for every second measured. That is the margin.
    """
    pairs = paired(sent, received)
    if not pairs:
        return None
    total_sent, total_arrived, margin = measured(pairs, uncounted)
    lost = max(0, total_sent - total_arrived)
    # An interval is recent if most of it is: its middle falls inside the last recent seconds.
    latest = [pair for pair in pairs if (pair[0].start + pair[0].end) / 2 >= pairs[-1][0].end - recent]
    return CableLoss(
        sender=sender,
        receiver=receiver,
        minutes=round((pairs[-1][0].end - pairs[0][0].start) / 60, 1),
        sent=total_sent,
        arrived=total_arrived,
        lost=lost,
        percent=loss_percent(lost, total_sent),
        margin_percent=loss_percent(margin, total_sent, 2),
        recent=recent_loss(latest, uncounted) if latest and len(latest) < len(pairs) else None,
    )


def paired(sent: Sequence[Packets], received: Sequence[Packets]) -> list[tuple[Packets, Packets]]:
    """Each interval one end of a cable measured, beside the other end's interval between the same two polls, oldest first."""
    ends = [interval.end for interval in received]
    pairs: list[tuple[Packets, Packets]] = []
    for one in sent:
        index = bisect.bisect_left(ends, one.end)
        for other in received[max(0, index - 1) : index + 1]:
            # The same two polls, at each end: half the shorter interval is far closer than the next poll.
            near = min(one.end - one.start, other.end - other.start) / 2
            if abs(other.end - one.end) < near and abs(other.start - one.start) < near:
                pairs.append((one, other))
                break
    return pairs


def measured(pairs: Sequence[tuple[Packets, Packets]], uncounted: float = 0.0) -> tuple[int, int, float]:
    """What the sender sent over paired intervals, what arrived, and the margin: see cable_loss."""

    def edge(one: Packets, other: Packets, apart: float) -> float:
        """What the sender sent while the two devices' counters could disagree at one end of a run."""
        # A link carrying only hellos sends a packet every few seconds, and one of them can still be on either side.
        return max(1.0, max(one.sent, other.arrived) / (one.end - one.start) * (COUNTER_LAG + apart))

    def apart(one: float, one_took: float, other: float, other_took: float) -> float:
        """How far apart two readings that arrived at one and other can have been read: each at most took before."""
        return max(one - (other - other_took), other - (one - one_took))

    margin = 0.0
    run_start = 0
    for index, (one, other) in enumerate(pairs):
        last = index + 1 == len(pairs) or pairs[index + 1][0].start != one.end or pairs[index + 1][1].start != other.end
        if last:
            first, first_other = pairs[run_start]
            margin += edge(first, first_other, apart(first.start, first.start_took, first_other.start, first_other.start_took))
            margin += edge(one, other, apart(one.end, one.end_took, other.end, other.end_took))
            run_start = index + 1
    margin += uncounted * sum(one.end - one.start for one, _ in pairs)
    return sum(one.sent for one, _ in pairs), sum(other.arrived for _, other in pairs), margin


def recent_loss(pairs: Sequence[tuple[Packets, Packets]], uncounted: float = 0.0) -> RecentLoss:
    """A cable's loss over its last paired intervals, measured on their own."""
    sent, arrived, margin = measured(pairs, uncounted)
    lost = max(0, sent - arrived)
    return RecentLoss(
        minutes=round((pairs[-1][0].end - pairs[0][0].start) / 60, 1),
        sent=sent,
        lost=lost,
        percent=loss_percent(lost, sent),
        margin_percent=loss_percent(margin, sent, 2),
    )


def loss_percent(part: float, sent: int, figures: int = 3) -> float:
    """part as a percent of sent, to so many significant figures, or 0 if nothing was sent."""
    return significant(100 * part / sent, figures) if sent else 0.0


def queue_drops(rates: Sequence[QueueRate], classes: dict[str, list[str]]) -> list[QueueDrops]:
    """Each queue that dropped packets in a port's queue rates over a window, with the forwarding classes it carries."""
    by_queue: dict[str, list[QueueRate]] = {}
    for found in rates:
        by_queue.setdefault(found.queue, []).append(found)
    drops = []
    for queue in sorted(by_queue, key=port_order):
        whole = combine_queues(by_queue[queue])
        if not whole.dropped_packets:
            continue
        given = whole.dropped_packets + whole.transmitted_packets
        drops.append(QueueDrops(
            queue=queue, forwarding_classes=classes.get(queue, []), dropped_packets=whole.dropped_packets,
            transmitted_packets=whole.transmitted_packets, percent=significant(100 * whole.dropped_packets / given),
        ))
    return drops


def summarize(
    device: str,
    port: str,
    rates: Sequence[Rate],
    latest: Rate,
    oper_state: str | None,
    drops: Sequence[QueueDrops] = (),
    drops_counted_in: str | None = None,
) -> InterfaceTraffic:
    """
    What one port's rates over a window say: rates read poll by poll or in rollups,
    the latest interval between polls, and its queues' drops. A platform that counts
    its queues' drops in a port counter too (drops_counted_in) has them taken out of
    it, so each drop is counted once, as the queue's.
    """
    whole = combine(rates)
    counted = {"out_errors": whole.out_errors, "out_discards": whole.out_discards}
    if drops_counted_in in counted:
        counted[drops_counted_in] = max(0, counted[drops_counted_in] - sum(drop.dropped_packets for drop in drops))

    def mbps(bps: float) -> float:
        return round(bps / 1e6, 3)

    def percent(bps: float) -> float | None:
        return round(100 * bps / latest.speed_bps, 3) if latest.speed_bps else None

    return InterfaceTraffic(
        device=device,
        interface=port,
        oper_state=oper_state,
        speed=speed_name(latest.speed_bps),
        minutes=round((whole.end - whole.start) / 60, 1),
        in_mbps=mbps(latest.in_bps),
        out_mbps=mbps(latest.out_bps),
        in_percent=percent(latest.in_bps),
        out_percent=percent(latest.out_bps),
        average_in_mbps=mbps(whole.in_bps),
        average_out_mbps=mbps(whole.out_bps),
        peak_in_mbps=mbps(whole.peak_in_bps),
        peak_out_mbps=mbps(whole.peak_out_bps),
        in_errors=whole.in_errors,
        out_errors=counted["out_errors"],
        in_discards=whole.in_discards,
        out_discards=counted["out_discards"],
        flaps=whole.flaps,
        queue_drops=list(drops),
    )


def port_order(name: str) -> list[str | int]:
    """Sort ports as people number them: ethernet-1/2 before ethernet-1/10."""
    return [int(part) if part.isdigit() else part for part in re.split(r"(\d+)", name)]


def chart_value(found: Rate, metric: Metric, direction: Literal["in", "out"]) -> float | None:
    """One point's value on a chart (an interval's, or a rollup's average), or None for utilization at an unknown speed."""
    if metric == "errors":
        return float(found.in_errors + found.in_discards if direction == "in" else found.out_errors + found.out_discards)
    bps = found.in_bps if direction == "in" else found.out_bps
    if metric == "traffic":
        return round(bps / 1e6, 3)
    return round(100 * bps / found.speed_bps, 4) if found.speed_bps else None


def describe_chart(chart: Chart) -> str:
    """What the model reads about a chart it drew: each line's latest value, average, and peak."""
    each = f" Each point is the average over {duration(chart.step)}." if chart.step and chart.metric != "errors" else ""
    lines = [
        f"Charted {chart.unit} for {', '.join(chart.ports)} over the last {duration(chart.minutes * 60)}.{each} The "
        f"chart is in the conversation, and it updates every {chart.interval:g} seconds."
    ]
    for line in chart.lines:
        values = [value for _, value in line.points]
        if not values:
            lines.append(f"{line.port} {line.direction}: nothing yet.")
            continue
        average = sum(values) / len(values)
        lines.append(f"{line.port} {line.direction}: now {values[-1]:g}, average {average:.3g}, peak {max(values):g}.")
    lines.append("Refer to the chart in your answer rather than repeating every number.")
    return "\n".join(lines)


def routed_instances(interfaces: list[Any] | str | None) -> list[str]:
    """The network instances whose routes are kept: each one a routed interface is in, or the default if none are known."""
    if not isinstance(interfaces, list):
        return ["default"]
    found = {item.network_instance for item in interfaces if item.mode == "routed" and item.network_instance}
    return sorted(found, key=lambda name: (name != "default", name)) or ["default"]


class Poller:
    """
    Polls every device in the inventory for its interface counters (and its output
    queues', where the platform reads them), every interval seconds, and keeps the
    samples in a store: the last hour in memory, unless it is given another. With
    history, each poll reads the device's tables too, and the store keeps each one
    whenever it changes. Run it with running(), which polls in the background until
    the block ends.
    """

    def __init__(
        self,
        inventory: Inventory,
        platforms: dict[str, type[Platform]] = PLATFORMS,
        interval: float = DEFAULT_INTERVAL,
        store: Store | None = None,
        clock: Callable[[], float] = time.time,
        history: bool = True,
    ) -> None:
        """clock is only for tests, which set the time each sample arrives."""
        self.interval = interval
        self.store = store or MemoryStore()
        self.history = history
        # The tables each device's platform can't read, which aren't asked for again, and those it has answered,
        # which a poll that can't reach the device leaves a gap in.
        self._unsupported: dict[str, set[str]] = {}
        self._answered: dict[str, set[str]] = {}
        self._inventory = inventory
        self._platforms = platforms
        self._clock = clock
        self._management = {
            device.name: platforms[device.platform].management_interfaces
            for device in inventory.devices
            if device.platform in platforms
        }
        self._drops_counted_in = {
            device.name: platforms[device.platform].queue_drops_counted_in
            for device in inventory.devices
            if device.platform in platforms
        }
        self._errors_left_out = {
            device.name: not platforms[device.platform].in_packets_count_errors
            for device in inventory.devices
            if device.platform in platforms
        }
        self._in_errors_include = {
            device.name: platforms[device.platform].in_errors_include
            for device in inventory.devices
            if device.platform in platforms
        }
        # Each device's error from its latest poll, while it keeps failing.
        self._errors: dict[str, str] = {}
        # How long each recent poll took, as far back as a window is read poll by poll. A poll can take longer than
        # the interval when a device is slow to answer, and the next begins when it ends.
        self._took: deque[float] = deque(maxlen=MOST_POINTS)
        self._users = 0
        self._task: asyncio.Task[None] | None = None

    async def poll(self) -> None:
        """
        Sample every device once, and read its tables, with history. Every device is
        logged in to first, and then every device's counters are asked for at once, so
        a cable's two ends are read as close together as the devices answer: an SSH
        login takes seconds, and SR Linux has none. A login that hasn't answered
        within LOGINS_AWAITED doesn't hold the others back any longer.
        """
        started = self._clock()
        logging_in = {device.name for device in self._inventory.devices}
        all_in = asyncio.Event()
        awaited = asyncio.get_running_loop().call_later(LOGINS_AWAITED, all_in.set)

        def logged_in(name: str) -> None:
            """A device is in, or won't be: once none is still logging in, every counter is read."""
            logging_in.discard(name)
            if not logging_in:
                all_in.set()

        async def one(name: str) -> None:
            counted: tuple[list[Any], list[Any]] | PlatformError | InventoryError
            tables: dict[str, list[Any] | str] = {}
            longest = self.longest
            took = 0.0
            try:
                async with connect(self._inventory, name, self._platforms) as platform:
                    try:
                        await platform.open()
                    finally:
                        logged_in(name)
                    await all_in.wait()
                    asked = self._clock()
                    try:
                        counted = await platform.counters()
                    except UnsupportedError as error:
                        # A platform that can't count its ports can still have its tables read.
                        counted = error
                    at = self._clock()
                    # A device that is slow to answer may have read its counters any moment after they were asked for.
                    took = at - asked
                    if self.history:
                        tables = await self.read_tables(name, platform)
            except (InventoryError, PlatformError) as error:
                logger.info("Polling %s failed: %s", name, error)
                counted, at = error, self._clock()
                tables = {table: str(error) for table in HISTORY if table in self._answered.get(name, ())}
            finally:
                # A device the inventory can't open never reaches its login.
                logged_in(name)
            if tables:
                try:
                    await self.store.keep_tables(self._clock(), name, tables, longest=longest)
                except StoreError as error:
                    logger.warning("Keeping %s's tables failed: %s", name, error)
            if not isinstance(counted, tuple):
                self._errors[name] = str(counted)
                return
            readings, queues = counted
            try:
                await self.store.add(at, readings, longest=longest, took=took)
                if queues:
                    await self.store.add_queues(at, queues, longest=longest)
            except StoreError as error:
                logger.warning("Keeping %s's counters failed: %s", name, error)
                self._errors[name] = f"{name} answered, but its counters couldn't be kept: {error}"
                return
            self._errors.pop(name, None)

        try:
            await asyncio.gather(*(one(device.name) for device in self._inventory.devices))
        finally:
            awaited.cancel()
            self._took.append(self._clock() - started)

    async def read_tables(self, name: str, platform: Platform) -> dict[str, list[Any] | str]:
        """
        One device's tables, each the rows it read or the error it failed with: routes
        for each network instance a routed interface is in. A table the platform can't
        read is left out, and not asked for again.
        """
        found: dict[str, list[Any] | str] = {}
        unsupported = self._unsupported.setdefault(name, set())
        for table in HISTORY:
            if table in unsupported:
                continue
            try:
                if table == "routes":
                    instances = routed_instances(found.get("interfaces"))
                    found[table] = [route for instance in instances for route in await platform.routes(instance)]
                else:
                    found[table] = await getattr(platform, table)()
            except UnsupportedError:
                unsupported.add(table)
            except PlatformError as error:
                logger.info("Reading %s's %s failed: %s", name, table, error)
                found[table] = str(error)
        self._answered.setdefault(name, set()).update(table for table, read in found.items() if isinstance(read, list))
        return found

    async def run(self) -> None:
        """Poll until cancelled: once now, again shortly after, then every interval."""
        await self.poll()
        await asyncio.sleep(min(FIRST_INTERVAL, self.interval))
        loop = asyncio.get_running_loop()
        due = loop.time()
        while True:
            await self.poll()
            # Keep to the interval however long a poll takes, without bunching up after a slow one.
            due = max(due + self.interval, loop.time())
            await asyncio.sleep(due - loop.time())

    @contextlib.asynccontextmanager
    async def running(self) -> AsyncIterator[Poller]:
        """
        Poll in the background while the block runs, with the store open. Nested blocks
        share one poller. Raises StoreError if the store can't be opened.
        """
        if self._users == 0:
            await self.store.open()
        self._users += 1
        if self._task is None:
            self._task = asyncio.create_task(self.run())
        try:
            yield self
        finally:
            self._users -= 1
            if self._users == 0 and self._task is not None:
                self._task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await self._task
                self._task = None
                await self.store.close()

    @property
    def longest(self) -> float:
        """
        The longest time between two reads, in seconds, that NetGPT measures across: more
        is a gap. That is LONGEST_GAP polls: intervals, or where a recent poll took longer
        than the interval (a device slow to answer holds the next poll back), as long as
        the slowest. A poller that wasn't running polled no slower, so its gap stays one.
        """
        return LONGEST_GAP * max(self.interval, max(self._took, default=0.0))

    @property
    def reach(self) -> float:
        """How far back, in seconds, statistics reach: as far as the store keeps anything."""
        return self.store.reach

    def now(self) -> float:
        """The time on the poller's clock, which stamps everything it keeps."""
        return self._clock()

    async def changes(
        self,
        devices: Sequence[str] | None,
        minutes: float,
        tables: Sequence[str] | None = None,
        keep: Callable[[Row], bool] | None = None,
        until: float | None = None,
    ) -> Changes:
        """
        What changed in the tables over the last minutes, as far back as the store keeps
        them, on the devices and tables named (or every one), narrowed to the rows keep
        takes, with the gaps in what is known: the minutes before until, if it is given,
        and before now if not. Raises StoreError if the store can't say.
        """
        now = self._clock()
        end = now if until is None else min(until, now)
        seconds = min(minutes * 60, self.store.history_reach - (now - end))
        since = end - seconds
        found = await self.store.snapshots(since, until=None if until is None else end, devices=devices, tables=tables)
        changes, gaps = changes_in(found, since, self.longest, keep)
        # Nothing kept yet is a history that begins now.
        begins = min((kept.at for kept in found), default=end)
        return Changes(minutes=seconds / 60, begins=begins if begins > since else None, changes=changes, gaps=gaps)

    async def summary(self, device: str, port: str, since: float, step: int | None) -> InterfaceTraffic | None:
        """One port's traffic since a moment, read in a step: None until there are two polls to compare after it."""
        rates = await self.store.rates(device, port, since, step)
        if not rates:
            return None
        latest = rates[-1]
        if step is not None:
            # The latest interval between polls ends where the latest rollup does. Once the store has dropped the
            # polls, the rollup's average is the latest there is.
            latest = (await self.store.rates(device, port, since=latest.end - 0.001) or [latest])[-1]
        last = await self.store.samples(device, port, since=self._clock())
        drops = queue_drops(await self.store.queue_rates(device, port, since, step), await self.store.queues(device, port))
        return summarize(
            device, port, rates, latest, last[-1].counters.oper_state if last else None, drops,
            self._drops_counted_in.get(device),
        )

    def errors_left_out(self, device: str) -> bool:
        """Whether a device's in_packets leaves out the packets that arrived with errors, so they are added to it."""
        return self._errors_left_out.get(device, True)

    def in_errors_include(self, device: str) -> str | None:
        """What a device's platform counts among its input errors besides damaged packets, if that is known."""
        return self._in_errors_include.get(device)

    async def dropped_in_errors(self, device: str, port: str, since: float) -> dict[float, int]:
        """
        What a port's queues dropped in each interval between polls since a moment, by
        when the interval ended, where its platform counts its queues' drops among its
        output errors too (SR Linux), so they can be taken out of them; nothing where not.
        """
        if self._drops_counted_in.get(device) != "out_errors":
            return {}
        found: dict[float, int] = {}
        for queue in await self.store.queue_rates(device, port, since):
            found[queue.end] = found.get(queue.end, 0) + queue.dropped_packets
        return found

    async def losses(
        self,
        ports: list[tuple[str, str]],
        cables: dict[tuple[str, str], tuple[str, str]],
        since: float,
        bundled: Collection[tuple[str, str]] = (),
    ) -> dict[tuple[str, str], tuple[CableLoss | None, CableLoss | None]]:
        """
        For each port on a cable, what never arrived from the cable's other end, and
        what it sent that never arrived there, from both ends' samples since a moment,
        poll by poll: at most the last MOST_POINTS polls. A cable with a member of an
        aggregate (bundled, as (device, port)) at either end allows for its LACP.
        """
        since = max(since, self._clock() - poll_by_poll(self.interval))
        read: dict[tuple[str, str], list[Packets]] = {}

        async def intervals(device: str, port: str) -> list[Packets]:
            if (device, port) not in read:
                samples = await self.store.samples(device, port, since)
                read[(device, port)] = packets(samples, self.longest, self._errors_left_out.get(device, True))
            return read[(device, port)]

        found = {}
        for near in ports:
            if (far := cables.get(near)) is None:
                continue
            here, there = f"{near[0]}:{near[1]}", f"{far[0]}:{far[1]}"
            uncounted = LACP_PER_SECOND if near in bundled or far in bundled else 0.0
            found[near] = (
                cable_loss(there, here, await intervals(*far), await intervals(*near), uncounted=uncounted),
                cable_loss(here, there, await intervals(*near), await intervals(*far), uncounted=uncounted),
            )
        return found

    async def traffic(
        self,
        devices: list[str] | None,
        minutes: float,
        cables: dict[tuple[str, str], tuple[str, str]] | None = None,
        bundled: Collection[tuple[str, str]] = (),
    ) -> tuple[list[InterfaceTraffic], list[DeviceError]]:
        """
        Each port's traffic over the last minutes, on the named devices or all of them,
        and why any device has none. A port on one of the cables, (device, port) to the
        same at the cable's other end, says what was lost on it each way, allowing for
        LACP where either end is a member of an aggregate (bundled).
        """
        known = [device.name for device in self._inventory.devices]
        names = devices or known
        cables = cables or {}
        seconds = min(minutes * 60, self.reach)
        since, step = self._clock() - seconds, step_for(seconds, self.interval)
        items: list[InterfaceTraffic] = []
        errors: list[DeviceError] = []
        polled = await self.ports()
        lost = await self.losses([(device, port) for device, port in polled if device in names], cables, since, bundled)
        for name in names:
            try:
                self._inventory.get(name)
            except InventoryError as error:
                errors.append(DeviceError(device=name, error=str(error)))
                continue
            ports = [port for device, port in polled if device == name]
            found = [summary for port in ports if (summary := await self.summary(name, port, since, step))]
            for summary in found:
                if (key := (name, summary.interface)) in lost:
                    summary.cable = f"{cables[key][0]}:{cables[key][1]}"
                    summary.lost_in, summary.lost_out = lost[key]
            items.extend(found)
            if name in self._errors:
                errors.append(DeviceError(device=name, error=self._errors[name]))
            elif not found:
                errors.append(
                    DeviceError(
                        device=name,
                        error=f"No rates yet: polling takes two samples {FIRST_INTERVAL:.0f} seconds apart to begin with, "
                        f"then one every {self.interval:g} seconds.",
                    )
                )
        return items, errors

    async def ports(self) -> list[tuple[str, str]]:
        """Every port polled so far, as (device, port), in inventory order and then port order."""
        order = {device.name: index for index, device in enumerate(self._inventory.devices)}
        return sorted(await self.store.ports(), key=lambda key: (order.get(key[0], len(order)), port_order(key[1])))

    async def resolve(self, names: list[str]) -> list[tuple[str, str]]:
        """
        The ports some names mean: device:port (or "device port") for one port, or a
        device for all its ports except management. Raises ChartError naming the ports
        polled when a name matches none of them.
        """
        polled = await self.ports()
        found: list[tuple[str, str]] = []
        for name in names:
            device, _, port = name.strip().replace(" ", ":", 1).partition(":")
            if port:
                matches = [(device, port)] if (device, port) in polled else []
            else:
                management = self._management.get(device)
                matches = [key for key in polled if key[0] == device and not (management and management.match(key[1]))]
            if not matches:
                known = ", ".join(f"{device}:{port}" for device, port in polled) or "none yet: polling has just begun"
                raise ChartError(f"No polled port is called '{name}'. Name a device, or one of its ports: {known}.")
            found.extend(match for match in matches if match not in found)
        if len(found) > MAX_CHART_PORTS:
            raise ChartError(
                f"That is {len(found)} ports; a chart has room for {MAX_CHART_PORTS}. Name fewer devices, or single ports."
            )
        return found

    async def chart(self, title: str, names: list[str], metric: Metric, minutes: float) -> Chart:
        """Chart some ports, named as resolve() takes them, over the last minutes."""
        ports = await self.resolve(names)
        seconds = min(minutes * 60, self.reach)
        since, step = self._clock() - seconds, step_for(seconds, self.interval)
        lines = []
        for device, port in ports:
            found = await self.store.rates(device, port, since, step)
            for direction in ("in", "out"):
                points = [(item.end, value) for item in found if (value := chart_value(item, metric, direction)) is not None]
                lines.append(ChartLine(port=f"{device}:{port}", direction=direction, points=points))
        return Chart(
            title=title,
            metric=metric,
            unit=UNITS[metric].format(step=per(step)),
            minutes=seconds / 60,
            interval=self.interval,
            step=step,
            ports=[f"{device}:{port}" for device, port in ports],
            lines=lines,
        )
