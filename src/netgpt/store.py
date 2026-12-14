"""
The store module keeps the interface counters the poller reads, so that statistics
can be worked out from them afterwards. A Store is where the samples go and where
they are read back. MemoryStore keeps the last window of them in this process, and
nothing survives a restart. TimescaleStore keeps them in TimescaleDB (PostgreSQL),
for days, across restarts (dev/compose.yml runs one).

As each sample arrives, the store works out the rate over the interval since that
port's previous one (rate()), once, so one place knows that a counter going
backwards is a reset. It keeps both: the counters as the devices reported them, and
each interval's rate. A rollup combines the intervals that end in a step of time
(5 minutes, an hour, a day) into one average, with the busiest interval's rate beside
it, so a long window is read without reading every poll. TimescaleDB keeps 5-minute
and hourly rollups for months and years after the polls themselves are gone.

Each port's output queues are kept the same way, beside it: their counters, what each
sent and dropped in each interval, and the rollups of those. A queue that has never
carried anything isn't kept (SR Linux has 16 a port, and most are never used), nor is
an interval in which a queue carried nothing.

The devices' tables are kept too, when they change (netgpt.history): each device's
table is a snapshot from the moment it first read that way to the last, and a read
that differs, or a device that couldn't be read, begins the next. TimescaleDB keeps
each distinct table's rows once, by their digest, so a table flapping between two
states costs a row a flap.
"""

from __future__ import annotations

import math
from abc import ABC, abstractmethod
from collections import deque
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any, TypeVar

from pydantic import BaseModel

from netgpt.history import Snapshot, digest, stable
from netgpt.primitives import InterfaceCounters, QueueCounters

DAY = 24 * 3600.0
# How much history MemoryStore keeps, in seconds: an hour of samples at the default interval is 120 per port.
DEFAULT_WINDOW = 3600.0
# How much raw history TimescaleStore keeps, every sample and every interval's rate: a week, after which TimescaleDB
# drops it.
DATABASE_WINDOW = 7 * DAY
# TimescaleStore's rollups, by step in seconds, and how long each is kept: 5-minute averages for 90 days, and hourly
# ones for two years.
ROLLUPS = {300: 90 * DAY, 3600: 730 * DAY}
# Every rollup's step is a whole number of these.
SHORTEST_STEP = 300
# How long TimescaleStore keeps a table's snapshots after they stopped being current: as long as the longest rollup.
# A table's latest snapshot is kept however old it is.
TABLE_WINDOW = max(ROLLUPS.values())

# The counters, in InterfaceCounters' order, as each sample's columns.
COUNTERS = (
    "in_octets", "out_octets", "in_packets", "out_packets", "in_errors", "out_errors", "in_discards", "out_discards",
    "carrier_transitions",
)
# The counters a rate is the difference of. Any of them going backwards means a reset.
COUNTED = ("in_octets", "out_octets", "in_errors", "out_errors", "in_discards", "out_discards")
# An output queue's counters, in QueueCounters' order, as each queue sample's columns and each queue rate's counts.
QUEUE_COUNTERS = ("transmitted_packets", "transmitted_octets", "dropped_packets", "dropped_octets")


# The --store option, for netgpt-mcp and netgpt-chat.
STORE_HELP = (
    "Where to keep the polled counters: memory (the last hour, gone on restart; the default), or a TimescaleDB URL "
    "such as postgresql://netgpt@127.0.0.1:5432/netgpt, whose password comes from ~/.pgpass or PGPASSWORD. "
    "dev/compose.yml runs one."
)


class StoreError(Exception):
    """The store couldn't keep or give back samples; the message says why, and never holds a password."""


@dataclass(frozen=True)
class Sample:
    """
    One port's counters, and when they arrived (seconds since the epoch). took is how
    long the device took to answer: its counters may have been read any moment of it.
    """

    at: float
    counters: InterfaceCounters
    took: float = 0.0


@dataclass(frozen=True)
class Rate:
    """
    One port's traffic over a stretch of time: one interval between two polls, or a
    rollup of every interval that ended in a step. Bits per second are averages over
    the seconds measured, and the peaks are the busiest single interval's. Errors,
    discards, and flaps are counts over the whole stretch.
    """

    start: float
    end: float
    seconds: float
    in_bps: float
    out_bps: float
    peak_in_bps: float
    peak_out_bps: float
    in_errors: int
    out_errors: int
    in_discards: int
    out_discards: int
    flaps: int | None
    speed_bps: int | None


@dataclass(frozen=True)
class QueueSample:
    """One output queue's counters, and when they arrived (seconds since the epoch)."""

    at: float
    counters: QueueCounters


@dataclass(frozen=True)
class QueueRate:
    """
    What one output queue sent and dropped over a stretch of time: one interval between
    two polls, or a rollup of every interval that ended in a step. Every figure is a
    count over the stretch.
    """

    device: str
    interface: str
    queue: str
    start: float
    end: float
    seconds: float
    transmitted_packets: int
    transmitted_octets: int
    dropped_packets: int
    dropped_octets: int


def differences(earlier: Any, later: Any, names: Sequence[str]) -> dict[str, int] | None:
    """How much each named counter grew from one reading to a later one, or None if any went backwards: a reset."""
    found = {name: getattr(later, name) - getattr(earlier, name) for name in names}
    return None if any(delta < 0 for delta in found.values()) else found


def measurable(seconds: float, longest: float | None) -> bool:
    """Whether two readings this far apart are an interval to measure: in order, and no gap of missed polls."""
    return seconds > 0 and (longest is None or seconds <= longest)


def rate(earlier: Sample, later: Sample, longest: float | None = None) -> Rate | None:
    """
    The traffic between two samples of one port, or None if a counter was reset in
    between, or if they are more than longest seconds apart.
    """
    seconds = later.at - earlier.at
    deltas = differences(earlier.counters, later.counters, COUNTED)
    if deltas is None or not measurable(seconds, longest):
        return None
    flaps = None
    if later.counters.carrier_transitions is not None and earlier.counters.carrier_transitions is not None:
        flaps = later.counters.carrier_transitions - earlier.counters.carrier_transitions
        if flaps < 0:
            return None
    in_bps, out_bps = deltas["in_octets"] * 8 / seconds, deltas["out_octets"] * 8 / seconds
    return Rate(
        start=earlier.at,
        end=later.at,
        seconds=seconds,
        in_bps=in_bps,
        out_bps=out_bps,
        peak_in_bps=in_bps,
        peak_out_bps=out_bps,
        in_errors=deltas["in_errors"],
        out_errors=deltas["out_errors"],
        in_discards=deltas["in_discards"],
        out_discards=deltas["out_discards"],
        flaps=flaps,
        speed_bps=later.counters.speed_bps,
    )


def combine(rates: Sequence[Rate]) -> Rate:
    """Several stretches of one port's traffic as one: the average over all their seconds, the busiest, and the counts."""
    seconds = sum(found.seconds for found in rates)
    flaps = [found.flaps for found in rates]
    speeds = [found.speed_bps for found in rates if found.speed_bps is not None]
    return Rate(
        start=min(found.start for found in rates),
        end=max(found.end for found in rates),
        seconds=seconds,
        in_bps=sum(found.in_bps * found.seconds for found in rates) / seconds,
        out_bps=sum(found.out_bps * found.seconds for found in rates) / seconds,
        peak_in_bps=max(found.peak_in_bps for found in rates),
        peak_out_bps=max(found.peak_out_bps for found in rates),
        in_errors=sum(found.in_errors for found in rates),
        out_errors=sum(found.out_errors for found in rates),
        in_discards=sum(found.in_discards for found in rates),
        out_discards=sum(found.out_discards for found in rates),
        flaps=None if None in flaps else sum(flap for flap in flaps if flap is not None),
        speed_bps=max(speeds, default=None),
    )


def queue_rate(earlier: QueueSample, later: QueueSample, longest: float | None = None) -> QueueRate | None:
    """
    What one queue sent and dropped between two samples, or None if a counter was
    reset in between, or if they are more than longest seconds apart.
    """
    seconds = later.at - earlier.at
    deltas = differences(earlier.counters, later.counters, QUEUE_COUNTERS)
    if deltas is None or not measurable(seconds, longest):
        return None
    queue = later.counters
    return QueueRate(device=queue.device, interface=queue.interface, queue=queue.queue, start=earlier.at, end=later.at,
                     seconds=seconds, **deltas)


def combine_queues(rates: Sequence[QueueRate]) -> QueueRate:
    """Several stretches of one queue's traffic as one: every count summed."""
    first = rates[0]
    counts = {name: sum(getattr(found, name) for found in rates) for name in QUEUE_COUNTERS}
    return QueueRate(
        device=first.device, interface=first.interface, queue=first.queue, start=min(found.start for found in rates),
        end=max(found.end for found in rates), seconds=sum(found.seconds for found in rates), **counts,
    )


def first_step(since: float, step: int) -> float:
    """Where the first whole step after a moment begins, counting steps from the epoch."""
    return math.ceil(since / step) * step


Stretch = TypeVar("Stretch", Rate, QueueRate)


def roll_up(
    rates: Sequence[Stretch], step: int, since: float, merge: Callable[[Sequence[Stretch]], Stretch] = combine
) -> list[Stretch]:
    """
    One port's (or one queue's) intervals combined by the step each ended in, for the
    steps that begin at or after a moment, oldest first. Steps are counted from the
    epoch, as TimescaleDB's time_bucket counts them.
    """
    begin = first_step(since, step)
    steps: dict[float, list[Stretch]] = {}
    for found in rates:
        bucket = math.floor(found.end / step) * step
        if bucket >= begin:
            steps.setdefault(bucket, []).append(found)
    return [merge(steps[bucket]) for bucket in sorted(steps)]


def in_order(rates: list[QueueRate]) -> list[QueueRate]:
    """A port's queue rates as every store gives them back: oldest first, then by queue."""
    return sorted(rates, key=lambda found: (found.end, found.queue))


def carried(counts: QueueCounters | QueueRate) -> bool:
    """Whether a queue's counters, or an interval of them, have anything in them."""
    return any(getattr(counts, name) for name in QUEUE_COUNTERS)


def check_step(step: int | None) -> None:
    if step is not None and (step <= 0 or step % SHORTEST_STEP):
        raise ValueError(f"A rollup's step is a whole number of {SHORTEST_STEP} seconds, not {step}.")


class Store(ABC):
    """
    Where the poller's samples are kept, with each interval's rate. Every method is
    async, so a store can be a database. window is how far back, in seconds, the
    store keeps every sample and interval; reach is how far back it keeps anything,
    rollups included, and no statistic reaches further. Open it before use and close
    it after; the poller does both while it runs.
    """

    def __init__(self, window: float) -> None:
        self.window = window
        # Each port's latest sample, which the next one's interval starts from, and each output queue's.
        self._latest: dict[tuple[str, str], Sample] = {}
        self._latest_queues: dict[tuple[str, str, str], QueueSample] = {}
        # Each device's tables' latest snapshots, without their rows: the digest is enough to tell a change.
        self._latest_tables: dict[tuple[str, str], Snapshot] = {}

    @property
    def reach(self) -> float:
        return self.window

    @property
    def history_reach(self) -> float:
        """How far back, in seconds, the store keeps tables' snapshots after they stopped being current."""
        return self.window

    async def open(self) -> None:
        """Get ready to keep and give back samples. Raises StoreError if it can't."""

    async def close(self) -> None:
        """Let go of whatever open() took hold of."""

    async def add(
        self, at: float, readings: Sequence[InterfaceCounters], longest: float | None = None, took: float = 0.0
    ) -> None:
        """
        Keep one poll's readings, which arrived at a moment, took seconds after they were
        asked for, and each port's rate since its previous reading. Each reading names its
        device and port. Two readings more than longest seconds apart aren't measured:
        polls were missed, or nothing was polling, and one average over the gap would
        stand in for every poll in it.
        """
        keys = [(reading.device, reading.interface) for reading in readings]
        if missing := [key for key in keys if key not in self._latest]:
            self._latest.update(await self._recall(missing, at))
        samples = [Sample(at, reading, took) for reading in readings]
        rates = [
            rate(self._latest[key], sample, longest) if key in self._latest else None for key, sample in zip(keys, samples)
        ]
        await self._keep(samples, rates)
        for key, sample in zip(keys, samples):
            # A sample that arrived at the same moment as the latest was still read after it.
            if key not in self._latest or self._latest[key].at <= sample.at:
                self._latest[key] = sample

    async def add_queues(self, at: float, readings: Sequence[QueueCounters], longest: float | None = None) -> None:
        """
        Keep one poll's output queue readings, which arrived at a moment, and what each
        queue sent and dropped since its previous reading, as add() does for ports. A
        queue that has carried nothing isn't kept, nor is an interval it carried nothing
        in; its reading is still the start of its next interval, so the first packets
        it carries are counted.
        """
        keys = [(reading.device, reading.interface, reading.queue) for reading in readings]
        if missing := [key for key in keys if key not in self._latest_queues]:
            self._latest_queues.update(await self._recall_queues(missing, at))
        samples = [QueueSample(at, reading) for reading in readings]
        rates = [
            queue_rate(self._latest_queues[key], sample, longest) if key in self._latest_queues else None
            for key, sample in zip(keys, samples)
        ]
        await self._keep_queues(
            [sample for sample in samples if carried(sample.counters)],
            [found for found in rates if found is not None and carried(found)],
        )
        for key, sample in zip(keys, samples):
            if key not in self._latest_queues or self._latest_queues[key].at <= sample.at:
                self._latest_queues[key] = sample

    async def keep_tables(
        self, at: float, device: str, tables: Mapping[str, Sequence[BaseModel] | str], longest: float | None = None
    ) -> None:
        """
        Keep one poll's tables from a device, read by a moment: each table's rows, or the
        error reading it failed with. A table that reads as it did last time is the same
        snapshot, seen again, unless the last time was more than longest seconds ago:
        then nothing is known of the time between, and a new snapshot begins, so the gap
        shows. Any other read begins a new snapshot.
        """
        keys = [(device, table) for table in tables]
        if missing := [key for key in keys if key not in self._latest_tables]:
            self._latest_tables.update(await self._recall_tables(missing, at))
        new: list[Snapshot] = []
        seen: list[Snapshot] = []
        for table, read in tables.items():
            rows = None if isinstance(read, str) else stable(table, read)
            named, error = (None, read) if isinstance(read, str) else (digest(rows or []), None)
            latest = self._latest_tables.get((device, table))
            if latest is not None and (latest.digest, latest.error) == (named, error) and measurable(at - latest.seen, longest):
                seen.append(replace(latest, seen=at))
            elif latest is None or latest.seen < at:
                new.append(Snapshot(device, table, at, at, named, rows, error))
        await self._keep_tables(new, seen)
        for kept in [*new, *seen]:
            self._latest_tables[(kept.device, kept.table)] = replace(kept, rows=None)

    async def _recall(self, ports: Sequence[tuple[str, str]], before: float) -> dict[tuple[str, str], Sample]:
        """Each port's latest sample kept before a moment, for ports this store hasn't had a sample of since it opened."""
        return {}

    async def _recall_tables(self, keys: Sequence[tuple[str, str]], before: float) -> dict[tuple[str, str], Snapshot]:
        """
        Each (device, table)'s latest snapshot begun before a moment, rows left out, for
        tables this store hasn't kept since it opened.
        """
        return {}

    async def _recall_queues(
        self, queues: Sequence[tuple[str, str, str]], before: float
    ) -> dict[tuple[str, str, str], QueueSample]:
        """Each queue's latest sample kept before a moment, for queues this store hasn't had a sample of since it opened."""
        return {}

    @abstractmethod
    async def _keep(self, samples: Sequence[Sample], rates: Sequence[Rate | None]) -> None:
        """Keep one poll's samples, and beside each the rate over the interval it ends (None when it wasn't measured)."""

    @abstractmethod
    async def _keep_queues(self, samples: Sequence[QueueSample], rates: Sequence[QueueRate]) -> None:
        """Keep one poll's queue samples that have carried something, and the intervals in which a queue did."""

    @abstractmethod
    async def _keep_tables(self, new: Sequence[Snapshot], seen: Sequence[Snapshot]) -> None:
        """
        Keep one device's poll of its tables: the snapshots it begins, with their rows,
        and the latest snapshots it read again, each with its seen moved on (no rows).
        """

    @abstractmethod
    async def snapshots(
        self,
        since: float,
        until: float | None = None,
        devices: Collection[str] | None = None,
        tables: Collection[str] | None = None,
    ) -> list[Snapshot]:
        """
        The devices' tables from a moment on, with their rows: for each device and table
        asked for (every one kept, if none are named), the snapshot current at since
        (the last begun at or before it, which may have stopped being seen before it),
        then each begun after it, up to until. In order of device, table, and time.
        """

    @abstractmethod
    async def ports(self) -> list[tuple[str, str]]:
        """Every port with samples, as (device, port), in no particular order."""

    @abstractmethod
    async def samples(self, device: str, port: str, since: float) -> list[Sample]:
        """
        One port's samples from a moment on, oldest first. The list starts with the
        last sample at or before the moment, so the first interval that ends after it
        can be measured.
        """

    @abstractmethod
    async def rates(self, device: str, port: str, since: float, step: int | None = None) -> list[Rate]:
        """
        One port's traffic from a moment on, oldest first. Without a step, each interval
        between polls that ends after the moment. With one (seconds, a whole number of
        SHORTEST_STEP), the intervals rolled up by the step each ended in, for the steps
        that begin at or after the moment.
        """

    @abstractmethod
    async def queue_rates(self, device: str, port: str, since: float, step: int | None = None) -> list[QueueRate]:
        """
        What each of one port's output queues sent and dropped from a moment on, as
        rates() reads a port: each interval a queue carried something in, or those
        rolled up by step, oldest first and then by queue.
        """

    @abstractmethod
    async def queues(self, device: str, port: str) -> dict[str, list[str]]:
        """Each of one port's output queues that has carried something, and the forwarding classes it last carried."""


class MemoryStore(Store):
    """The last window seconds of samples and rates, in this process. Nothing survives a restart."""

    def __init__(self, window: float = DEFAULT_WINDOW) -> None:
        super().__init__(window)
        self._samples: dict[tuple[str, str], deque[Sample]] = {}
        self._rates: dict[tuple[str, str], deque[Rate]] = {}
        # Each port's queue intervals, every queue's together, and each queue's forwarding classes.
        self._queue_rates: dict[tuple[str, str], deque[QueueRate]] = {}
        self._classes: dict[tuple[str, str], dict[str, list[str]]] = {}
        # Each device's tables' snapshots, oldest first, by (device, table).
        self._snapshots: dict[tuple[str, str], deque[Snapshot]] = {}

    async def _keep(self, samples: Sequence[Sample], rates: Sequence[Rate | None]) -> None:
        for sample, found in zip(samples, rates):
            key = (sample.counters.device, sample.counters.interface)
            series = self._samples.setdefault(key, deque())
            series.append(sample)
            while series[0].at < sample.at - self.window:
                series.popleft()
            intervals = self._rates.setdefault(key, deque())
            if found is not None:
                intervals.append(found)
            while intervals and intervals[0].end < sample.at - self.window:
                intervals.popleft()

    async def _keep_queues(self, samples: Sequence[QueueSample], rates: Sequence[QueueRate]) -> None:
        for sample in samples:
            queue = sample.counters
            self._classes.setdefault((queue.device, queue.interface), {})[queue.queue] = queue.forwarding_classes
        for found in rates:
            self._queue_rates.setdefault((found.device, found.interface), deque()).append(found)
        if samples:
            oldest = samples[0].at - self.window
            for intervals in self._queue_rates.values():
                while intervals and intervals[0].end < oldest:
                    intervals.popleft()

    async def _keep_tables(self, new: Sequence[Snapshot], seen: Sequence[Snapshot]) -> None:
        for kept in seen:
            series = self._snapshots.get((kept.device, kept.table))
            if series and series[-1].at == kept.at:
                series[-1] = replace(series[-1], seen=kept.seen)
        for kept in new:
            series = self._snapshots.setdefault((kept.device, kept.table), deque())
            series.append(kept)
            # A table's latest snapshot is kept however old it is: it is still what the table says.
            while len(series) > 1 and series[0].seen < kept.at - self.window:
                series.popleft()

    async def snapshots(
        self,
        since: float,
        until: float | None = None,
        devices: Collection[str] | None = None,
        tables: Collection[str] | None = None,
    ) -> list[Snapshot]:
        found: list[Snapshot] = []
        for (device, table), series in sorted(self._snapshots.items()):
            if (devices is not None and device not in devices) or (tables is not None and table not in tables):
                continue
            begun = [kept for kept in series if kept.at <= since][-1:]
            found.extend([*begun, *(kept for kept in series if since < kept.at and (until is None or kept.at <= until))])
        return found

    async def ports(self) -> list[tuple[str, str]]:
        return list(self._samples)

    async def samples(self, device: str, port: str, since: float) -> list[Sample]:
        series = list(self._samples.get((device, port), ()))
        start = max((index for index, sample in enumerate(series) if sample.at <= since), default=0)
        return series[start:]

    async def rates(self, device: str, port: str, since: float, step: int | None = None) -> list[Rate]:
        check_step(step)
        intervals = list(self._rates.get((device, port), ()))
        if step is None:
            return [found for found in intervals if found.end > since]
        return roll_up(intervals, step, since)

    async def queue_rates(self, device: str, port: str, since: float, step: int | None = None) -> list[QueueRate]:
        check_step(step)
        intervals = list(self._queue_rates.get((device, port), ()))
        if step is None:
            return in_order([found for found in intervals if found.end > since])
        by_queue: dict[str, list[QueueRate]] = {}
        for found in intervals:
            by_queue.setdefault(found.queue, []).append(found)
        return in_order([rolled for each in by_queue.values() for rolled in roll_up(each, step, since, combine_queues)])

    async def queues(self, device: str, port: str) -> dict[str, list[str]]:
        return dict(self._classes.get((device, port), {}))


def timestamp(seconds: float) -> datetime:
    return datetime.fromtimestamp(seconds, UTC)


# Each rollup's columns, which every step's rollup has alike, so one can be rolled up again into longer steps.
ROLLUP_COLUMNS = (
    "min(start) AS start, max(at) AS at, sum({seconds}) AS seconds, sum({in_bits}) AS in_bits, "
    "sum({out_bits}) AS out_bits, max({peak_in}) AS peak_in_bps, max({peak_out}) AS peak_out_bps, "
    "sum(in_errors) AS in_errors, sum(out_errors) AS out_errors, sum(in_discards) AS in_discards, "
    "sum(out_discards) AS out_discards, sum(flaps) AS flaps, sum({intervals}) AS intervals, "
    "sum({flaps_counted}) AS flaps_counted, max(speed_bps) AS speed_bps"
)
# From the intervals themselves: each is its own peak, and counts one interval.
OF_INTERVALS = ROLLUP_COLUMNS.format(
    seconds="extract(epoch FROM at - start)", in_bits="in_bps * extract(epoch FROM at - start)",
    out_bits="out_bps * extract(epoch FROM at - start)", peak_in="in_bps", peak_out="out_bps", intervals="1",
    flaps_counted="(flaps IS NOT NULL)::int",
)
# From a shorter rollup.
OF_ROLLUPS = ROLLUP_COLUMNS.format(
    seconds="seconds", in_bits="in_bits", out_bits="out_bits", peak_in="peak_in_bps", peak_out="peak_out_bps",
    intervals="intervals", flaps_counted="flaps_counted",
)
# Each rollup's continuous aggregate, what it is made from, and that source's time column.
ROLLUP_VIEWS = {
    300: ("interface_rates_5m", "interface_rates", OF_INTERVALS, "at"),
    3600: ("interface_rates_1h", "interface_rates_5m", OF_ROLLUPS, "bucket"),
}
# A queue's rollups are sums, of its intervals or of a shorter rollup alike.
QUEUE_ROLLUP_COLUMNS = (
    "min(start) AS start, max(at) AS at, sum({seconds}) AS seconds, "
    + ", ".join(f"sum({name}) AS {name}" for name in QUEUE_COUNTERS)
)
QUEUE_OF_INTERVALS = QUEUE_ROLLUP_COLUMNS.format(seconds="extract(epoch FROM at - start)")
QUEUE_OF_ROLLUPS = QUEUE_ROLLUP_COLUMNS.format(seconds="seconds")
QUEUE_ROLLUP_VIEWS = {
    300: ("queue_rates_5m", "queue_rates", QUEUE_OF_INTERVALS, "at"),
    3600: ("queue_rates_1h", "queue_rates_5m", QUEUE_OF_ROLLUPS, "bucket"),
}


class TimescaleStore(Store):
    """
    Samples and rates in TimescaleDB, kept for window seconds (a week unless told
    otherwise), and their rollups for longer, across restarts. The URL names no
    password: libpq finds it in ~/.pgpass (chmod 600) or PGPASSWORD, so it is never
    on a command line or in a log.
    """

    def __init__(self, url: str, window: float = DATABASE_WINDOW) -> None:
        from psycopg.conninfo import conninfo_to_dict

        try:
            settings = conninfo_to_dict(url)
        except Exception as error:
            raise StoreError(f"Not a PostgreSQL URL: {error}") from None
        if settings.get("password"):
            raise StoreError(
                "Put the store's password in ~/.pgpass (chmod 600) or PGPASSWORD, not in its URL, where anyone who can "
                "list processes sees it."
            )
        if window < 3600:
            raise StoreError("A TimescaleDB store keeps at least an hour of samples, so its rollups can be refreshed.")
        super().__init__(window)
        self.url = url
        self._pool: Any = None

    @property
    def reach(self) -> float:
        return max(self.window, *ROLLUPS.values())

    @property
    def history_reach(self) -> float:
        return max(self.window, TABLE_WINDOW)

    async def open(self) -> None:
        from psycopg import AsyncConnection, Error
        from psycopg_pool import AsyncConnectionPool, PoolTimeout

        if self._pool is not None:
            return
        # One connection first, to make the tables: a pool that can't connect only says it timed out, and this
        # says why (refused, no such database, password).
        try:
            async with await AsyncConnection.connect(self.url, connect_timeout=10) as connection:
                await self._create(connection)
        except Error as error:
            raise StoreError(f"Can't use the store at {self.url}: {error}") from None
        # Each connection is checked as it is handed out, so one the server dropped (a restart) is replaced
        # rather than failing a poll.
        pool = AsyncConnectionPool(self.url, min_size=1, max_size=4, open=False, check=AsyncConnectionPool.check_connection)
        try:
            await pool.open(wait=True, timeout=10)
        except PoolTimeout as error:
            await pool.close()
            raise StoreError(f"Can't use the store at {self.url}: {error}") from None
        self._pool = pool

    async def _create(self, connection: Any) -> None:
        """Make the tables and rollups if they aren't there, and drop what is older than each keeps."""
        columns = ", ".join(f"{name} numeric(20)" + (" NOT NULL" if name != "carrier_transitions" else "") for name in COUNTERS)
        # Two NetGPTs starting at once would both make the tables, and IF NOT EXISTS doesn't stop two at the same
        # moment. This is one transaction, and the lock is held until it commits.
        await connection.execute("SELECT pg_advisory_xact_lock(hashtext('netgpt.store'))")
        # Counters are unsigned 64-bit, past bigint's reach, so they are numeric.
        await connection.execute("CREATE EXTENSION IF NOT EXISTS timescaledb")
        await connection.execute(
            "CREATE TABLE IF NOT EXISTS interface_samples (at timestamptz NOT NULL, device text NOT NULL, "
            f"interface text NOT NULL, oper_state text, speed_bps bigint, {columns}, took real)"
        )
        # How long the device took to answer: samples kept before there was a column for it have none.
        await connection.execute("ALTER TABLE interface_samples ADD COLUMN IF NOT EXISTS took real")
        await connection.execute(
            "SELECT create_hypertable('interface_samples', by_range('at', INTERVAL '1 day'), if_not_exists => TRUE)"
        )
        await connection.execute(
            "CREATE INDEX IF NOT EXISTS interface_samples_port ON interface_samples (device, interface, at DESC)"
        )
        # Each interval between two polls of a port: from start to at, the sample that ends it.
        await connection.execute(
            "CREATE TABLE IF NOT EXISTS interface_rates (start timestamptz NOT NULL, at timestamptz NOT NULL, "
            "device text NOT NULL, interface text NOT NULL, in_bps double precision NOT NULL, "
            "out_bps double precision NOT NULL, in_errors bigint NOT NULL, out_errors bigint NOT NULL, "
            "in_discards bigint NOT NULL, out_discards bigint NOT NULL, flaps bigint, speed_bps bigint)"
        )
        await connection.execute(
            "SELECT create_hypertable('interface_rates', by_range('at', INTERVAL '1 day'), if_not_exists => TRUE)"
        )
        await connection.execute("CREATE INDEX IF NOT EXISTS interface_rates_port ON interface_rates (device, interface, at DESC)")
        # Every port ever polled, so listing them doesn't scan a week of samples.
        await connection.execute(
            "CREATE TABLE IF NOT EXISTS interface_ports (device text NOT NULL, interface text NOT NULL, "
            "last_at timestamptz NOT NULL, PRIMARY KEY (device, interface))"
        )
        # Each output queue that has carried something, beside its port: its counters, and what it sent and dropped
        # in each interval it carried something in.
        queue_columns = ", ".join(f"{name} numeric(20) NOT NULL" for name in QUEUE_COUNTERS)
        await connection.execute(
            "CREATE TABLE IF NOT EXISTS queue_samples (at timestamptz NOT NULL, device text NOT NULL, "
            f"interface text NOT NULL, queue text NOT NULL, {queue_columns})"
        )
        await connection.execute(
            "SELECT create_hypertable('queue_samples', by_range('at', INTERVAL '1 day'), if_not_exists => TRUE)"
        )
        await connection.execute(
            "CREATE INDEX IF NOT EXISTS queue_samples_queue ON queue_samples (device, interface, queue, at DESC)"
        )
        counts = ", ".join(f"{name} bigint NOT NULL" for name in QUEUE_COUNTERS)
        await connection.execute(
            "CREATE TABLE IF NOT EXISTS queue_rates (start timestamptz NOT NULL, at timestamptz NOT NULL, "
            f"device text NOT NULL, interface text NOT NULL, queue text NOT NULL, {counts})"
        )
        await connection.execute(
            "SELECT create_hypertable('queue_rates', by_range('at', INTERVAL '1 day'), if_not_exists => TRUE)"
        )
        await connection.execute("CREATE INDEX IF NOT EXISTS queue_rates_port ON queue_rates (device, interface, at DESC)")
        # Each queue's forwarding classes, as last read.
        await connection.execute(
            "CREATE TABLE IF NOT EXISTS interface_queues (device text NOT NULL, interface text NOT NULL, "
            "queue text NOT NULL, forwarding_classes text[] NOT NULL, last_at timestamptz NOT NULL, "
            "PRIMARY KEY (device, interface, queue))"
        )
        # The rollups are continuous aggregates, read in real time: what TimescaleDB hasn't stored yet, it works out
        # from the source when asked.
        views = [(step, *view, "device, interface") for step, view in ROLLUP_VIEWS.items()]
        views += [(step, *view, "device, interface, queue") for step, view in QUEUE_ROLLUP_VIEWS.items()]
        for step, view, source, rolled, time, keys in views:
            bucket = f"time_bucket(INTERVAL '{step} seconds', {time})"
            await connection.execute(
                f"CREATE MATERIALIZED VIEW IF NOT EXISTS {view} WITH (timescaledb.continuous, "
                f"timescaledb.materialized_only = false) AS SELECT {bucket} AS bucket, {keys}, {rolled} "
                f"FROM {source} GROUP BY {bucket}, {keys} WITH NO DATA"
            )
        # Each step's rollup is stored once the step is over. A refresh works out what is new since the last one,
        # back as far as its start offset: far, so a pause in refreshing leaves no step unstored, but not past what
        # the source keeps, or it would empty steps whose intervals are gone.
        refresh = {300: timedelta(seconds=self.window / 2), 3600: timedelta(seconds=ROLLUPS[300] / 3)}
        for step, view, *_ in views:
            await connection.execute(f"SELECT remove_continuous_aggregate_policy('{view}', if_exists => TRUE)")
            await connection.execute(
                f"SELECT add_continuous_aggregate_policy('{view}', start_offset => %s, end_offset => %s, "
                "schedule_interval => %s)",
                (refresh[step], timedelta(seconds=step), timedelta(seconds=step)),
            )
        keeps = {table: self.window for table in ("interface_samples", "interface_rates", "queue_samples", "queue_rates")}
        keeps.update({view: ROLLUPS[step] for step, view, *_ in views})
        for table, seconds in keeps.items():
            await connection.execute(f"SELECT remove_retention_policy('{table}', if_exists => TRUE)")
            await connection.execute(f"SELECT add_retention_policy('{table}', %s)", (timedelta(seconds=seconds),))
        # The devices' tables: each distinct table's rows once, by their digest, and each snapshot of a device's table
        # naming them (or the error reading it failed with). Snapshots are few, one a change, so they aren't a
        # hypertable, and TimescaleDB's retention would drop a table's latest snapshot if it stayed current long enough.
        await connection.execute("CREATE TABLE IF NOT EXISTS table_rows (digest text PRIMARY KEY, rows jsonb NOT NULL)")
        await connection.execute(
            "CREATE TABLE IF NOT EXISTS table_snapshots (device text NOT NULL, table_name text NOT NULL, "
            "at timestamptz NOT NULL, seen timestamptz NOT NULL, digest text, error text, PRIMARY KEY (device, table_name, at))"
        )
        await connection.execute("CREATE INDEX IF NOT EXISTS table_snapshots_digest ON table_snapshots (digest)")
        # Snapshots stop being kept TABLE_WINDOW after they stopped being current, and rows once no snapshot names them.
        await connection.execute(
            "DELETE FROM table_snapshots s WHERE seen < now() - %s AND EXISTS (SELECT 1 FROM table_snapshots later "
            "WHERE later.device = s.device AND later.table_name = s.table_name AND later.at > s.at)",
            (timedelta(seconds=max(self.window, TABLE_WINDOW)),),
        )
        await connection.execute(
            "DELETE FROM table_rows r WHERE NOT EXISTS (SELECT 1 FROM table_snapshots s WHERE s.digest = r.digest)"
        )

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    def _ready(self) -> Any:
        if self._pool is None:
            raise StoreError("The store isn't open.")
        return self._pool

    async def _recall(self, ports: Sequence[tuple[str, str]], before: float) -> dict[tuple[str, str], Sample]:
        from psycopg import Error

        columns = "s.at, s.oper_state, s.speed_bps, s.took, " + ", ".join(f"s.{name}" for name in COUNTERS)
        query = (
            f"SELECT p.device, p.interface, {columns} FROM unnest(%s::text[], %s::text[]) AS p(device, interface) "
            "CROSS JOIN LATERAL (SELECT * FROM interface_samples WHERE device = p.device AND interface = p.interface "
            "AND at < %s ORDER BY at DESC LIMIT 1) s"
        )
        devices, interfaces = [device for device, _ in ports], [interface for _, interface in ports]
        try:
            async with self._ready().connection() as connection:
                rows = await (await connection.execute(query, (devices, interfaces, timestamp(before)))).fetchall()
        except Error as error:
            raise StoreError(f"Couldn't read the latest samples before {before:.0f}: {error}") from None
        return {(device, interface): self._sample(device, interface, row) for device, interface, *row in rows}

    async def _recall_queues(
        self, queues: Sequence[tuple[str, str, str]], before: float
    ) -> dict[tuple[str, str, str], QueueSample]:
        from psycopg import Error

        columns = ", ".join(f"s.{name}" for name in QUEUE_COUNTERS)
        query = (
            f"SELECT q.device, q.interface, q.queue, s.at, {columns} "
            "FROM unnest(%s::text[], %s::text[], %s::text[]) AS q(device, interface, queue) "
            "CROSS JOIN LATERAL (SELECT * FROM queue_samples WHERE device = q.device AND interface = q.interface "
            "AND queue = q.queue AND at < %s ORDER BY at DESC LIMIT 1) s"
        )
        devices, interfaces, names = ([key[index] for key in queues] for index in range(3))
        try:
            async with self._ready().connection() as connection:
                rows = await (await connection.execute(query, (devices, interfaces, names, timestamp(before)))).fetchall()
        except Error as error:
            raise StoreError(f"Couldn't read the queues' latest samples before {before:.0f}: {error}") from None
        found = {}
        for device, interface, queue, at, *counts in rows:
            values = {name: int(value) for name, value in zip(QUEUE_COUNTERS, counts)}
            found[(device, interface, queue)] = QueueSample(
                at.timestamp(), QueueCounters(device=device, interface=interface, queue=queue, **values)
            )
        return found

    async def _keep_queues(self, samples: Sequence[QueueSample], rates: Sequence[QueueRate]) -> None:
        from psycopg import Error

        names = ", ".join(QUEUE_COUNTERS)
        try:
            async with self._ready().connection() as connection:
                async with connection.cursor() as cursor:
                    async with cursor.copy(f"COPY queue_samples (at, device, interface, queue, {names}) FROM STDIN") as copy:
                        for sample in samples:
                            queue = sample.counters
                            await copy.write_row([timestamp(sample.at), queue.device, queue.interface, queue.queue,
                                                  *(getattr(queue, name) for name in QUEUE_COUNTERS)])
                    copy_sql = f"COPY queue_rates (start, at, device, interface, queue, {names}) FROM STDIN"
                    async with cursor.copy(copy_sql) as copy:
                        for found in rates:
                            await copy.write_row([timestamp(found.start), timestamp(found.end), found.device,
                                                  found.interface, found.queue,
                                                  *(getattr(found, name) for name in QUEUE_COUNTERS)])
                    await cursor.executemany(
                        "INSERT INTO interface_queues (device, interface, queue, forwarding_classes, last_at) "
                        "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (device, interface, queue) DO UPDATE SET "
                        "forwarding_classes = excluded.forwarding_classes, last_at = excluded.last_at "
                        "WHERE interface_queues.last_at <= excluded.last_at",
                        [(sample.counters.device, sample.counters.interface, sample.counters.queue,
                          sample.counters.forwarding_classes, timestamp(sample.at)) for sample in samples],
                    )
        except Error as error:
            at = samples[0].at if samples else 0
            raise StoreError(f"Couldn't keep the queues' samples from {at:.0f}: {error}") from None

    async def _keep(self, samples: Sequence[Sample], rates: Sequence[Rate | None]) -> None:
        from psycopg import Error

        names = ", ".join(COUNTERS)
        try:
            async with self._ready().connection() as connection:
                async with connection.cursor() as cursor:
                    copy_sql = (
                        f"COPY interface_samples (at, device, interface, oper_state, speed_bps, took, {names}) FROM STDIN"
                    )
                    async with cursor.copy(copy_sql) as copy:
                        for sample in samples:
                            reading = sample.counters
                            counters = [getattr(reading, name) for name in COUNTERS]
                            await copy.write_row([timestamp(sample.at), reading.device, reading.interface,
                                                  reading.oper_state, reading.speed_bps, sample.took, *counters])
                    copy_sql = (
                        "COPY interface_rates (start, at, device, interface, in_bps, out_bps, in_errors, out_errors, "
                        "in_discards, out_discards, flaps, speed_bps) FROM STDIN"
                    )
                    async with cursor.copy(copy_sql) as copy:
                        for sample, found in zip(samples, rates):
                            if found is None:
                                continue
                            await copy.write_row([
                                timestamp(found.start), timestamp(found.end), sample.counters.device,
                                sample.counters.interface, found.in_bps, found.out_bps, found.in_errors, found.out_errors,
                                found.in_discards, found.out_discards, found.flaps, found.speed_bps,
                            ])
                    await cursor.executemany(
                        "INSERT INTO interface_ports (device, interface, last_at) VALUES (%s, %s, %s) "
                        "ON CONFLICT (device, interface) "
                        "DO UPDATE SET last_at = greatest(interface_ports.last_at, excluded.last_at)",
                        [(sample.counters.device, sample.counters.interface, timestamp(sample.at)) for sample in samples],
                    )
        except Error as error:
            at = samples[0].at if samples else 0
            raise StoreError(f"Couldn't keep the samples from {at:.0f}: {error}") from None

    async def _recall_tables(self, keys: Sequence[tuple[str, str]], before: float) -> dict[tuple[str, str], Snapshot]:
        from psycopg import Error

        query = (
            "SELECT k.device, k.table_name, s.at, s.seen, s.digest, s.error "
            "FROM unnest(%s::text[], %s::text[]) AS k(device, table_name) CROSS JOIN LATERAL (SELECT * FROM table_snapshots "
            "WHERE device = k.device AND table_name = k.table_name AND at < %s ORDER BY at DESC LIMIT 1) s"
        )
        devices, tables = [device for device, _ in keys], [table for _, table in keys]
        try:
            async with self._ready().connection() as connection:
                rows = await (await connection.execute(query, (devices, tables, timestamp(before)))).fetchall()
        except Error as error:
            raise StoreError(f"Couldn't read the tables' latest snapshots before {before:.0f}: {error}") from None
        return {
            (device, table): Snapshot(device, table, at.timestamp(), seen.timestamp(), named, None, error)
            for device, table, at, seen, named, error in rows
        }

    async def _keep_tables(self, new: Sequence[Snapshot], seen: Sequence[Snapshot]) -> None:
        from psycopg import Error
        from psycopg.types.json import Jsonb

        if not new and not seen:
            return
        rows = {kept.digest: kept.rows for kept in new if kept.digest is not None and kept.rows is not None}
        try:
            async with self._ready().connection() as connection:
                async with connection.cursor() as cursor:
                    await cursor.executemany(
                        "INSERT INTO table_rows (digest, rows) VALUES (%s, %s) ON CONFLICT (digest) DO NOTHING",
                        [(named, Jsonb(found)) for named, found in rows.items()],
                    )
                    await cursor.executemany(
                        "INSERT INTO table_snapshots (device, table_name, at, seen, digest, error) "
                        "VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
                        [(kept.device, kept.table, timestamp(kept.at), timestamp(kept.seen), kept.digest, kept.error)
                         for kept in new],
                    )
                    await cursor.executemany(
                        "UPDATE table_snapshots SET seen = greatest(seen, %s) WHERE device = %s AND table_name = %s AND at = %s",
                        [(timestamp(kept.seen), kept.device, kept.table, timestamp(kept.at)) for kept in seen],
                    )
        except Error as error:
            first = (new or seen)[0]
            raise StoreError(f"Couldn't keep {first.device}'s tables from {first.seen:.0f}: {error}") from None

    async def snapshots(
        self,
        since: float,
        until: float | None = None,
        devices: Collection[str] | None = None,
        tables: Collection[str] | None = None,
    ) -> list[Snapshot]:
        from psycopg import Error

        # Ordered as Python orders text, as MemoryStore does, rather than by the database's collation.
        query = (
            "WITH asked AS (SELECT * FROM table_snapshots WHERE (%(devices)s::text[] IS NULL OR device = ANY(%(devices)s)) "
            "AND (%(tables)s::text[] IS NULL OR table_name = ANY(%(tables)s))) "
            "SELECT s.device, s.table_name, s.at, s.seen, s.digest, s.error, r.rows FROM ("
            "(SELECT DISTINCT ON (device, table_name) * FROM asked WHERE at <= %(since)s ORDER BY device, table_name, at DESC) "
            "UNION ALL (SELECT * FROM asked WHERE at > %(since)s AND (%(until)s::timestamptz IS NULL OR at <= %(until)s))"
            ") s LEFT JOIN table_rows r ON r.digest = s.digest "
            'ORDER BY s.device COLLATE "C", s.table_name COLLATE "C", s.at'
        )
        values = {
            "devices": None if devices is None else list(devices),
            "tables": None if tables is None else list(tables),
            "since": timestamp(since),
            "until": None if until is None else timestamp(until),
        }
        try:
            async with self._ready().connection() as connection:
                rows = await (await connection.execute(query, values)).fetchall()
        except Error as error:
            raise StoreError(f"Couldn't read the tables' snapshots: {error}") from None
        return [
            Snapshot(device, table, at.timestamp(), seen.timestamp(), named, found, error)
            for device, table, at, seen, named, error, found in rows
        ]

    async def ports(self) -> list[tuple[str, str]]:
        from psycopg import Error

        try:
            async with self._ready().connection() as connection:
                rows = await (await connection.execute("SELECT device, interface FROM interface_ports")).fetchall()
        except Error as error:
            raise StoreError(f"Couldn't list the ports: {error}") from None
        return [(device, interface) for device, interface in rows]

    @staticmethod
    def _sample(device: str, port: str, row: Sequence[Any]) -> Sample:
        """A sample from its row: at, oper_state, speed_bps, took, then the counters."""
        at, oper_state, speed_bps, took, *counters = row
        values = {name: None if value is None else int(value) for name, value in zip(COUNTERS, counters)}
        reading = InterfaceCounters(device=device, interface=port, oper_state=oper_state, speed_bps=speed_bps, **values)
        return Sample(at.timestamp(), reading, took or 0.0)

    async def samples(self, device: str, port: str, since: float) -> list[Sample]:
        from psycopg import Error

        columns = "at, oper_state, speed_bps, took, " + ", ".join(COUNTERS)
        where = "device = %(device)s AND interface = %(port)s"
        # The last sample at or before the moment, then every one after it.
        query = (
            f"SELECT * FROM ((SELECT {columns} FROM interface_samples WHERE {where} AND at <= %(since)s "
            f"ORDER BY at DESC LIMIT 1) UNION ALL (SELECT {columns} FROM interface_samples WHERE {where} "
            "AND at > %(since)s)) found ORDER BY at"
        )
        values = {"device": device, "port": port, "since": timestamp(since)}
        try:
            async with self._ready().connection() as connection:
                rows = await (await connection.execute(query, values)).fetchall()
        except Error as error:
            raise StoreError(f"Couldn't read {device}:{port}'s samples: {error}") from None
        return [self._sample(device, port, row) for row in rows]

    async def rates(self, device: str, port: str, since: float, step: int | None = None) -> list[Rate]:
        from psycopg import Error

        check_step(step)
        values: dict[str, Any] = {"device": device, "port": port}
        where = "device = %(device)s AND interface = %(port)s"
        if step is None:
            query = (
                "SELECT start, at, in_bps, out_bps, in_errors, out_errors, in_discards, out_discards, flaps, speed_bps "
                f"FROM interface_rates WHERE {where} AND at > %(since)s ORDER BY at"
            )
            values["since"] = timestamp(since)
        else:
            # The longest rollup the step is a whole number of, rolled up again into the step.
            view = ROLLUP_VIEWS[max(rollup for rollup in ROLLUP_VIEWS if step % rollup == 0)][0]
            query = (
                f"SELECT {OF_ROLLUPS} FROM {view} WHERE {where} AND bucket >= %(begin)s "
                "GROUP BY time_bucket(make_interval(secs => %(step)s), bucket, origin => %(origin)s) ORDER BY 2"
            )
            values.update(begin=timestamp(first_step(since, step)), step=step, origin=timestamp(0))
        try:
            async with self._ready().connection() as connection:
                rows = await (await connection.execute(query, values)).fetchall()
        except Error as error:
            raise StoreError(f"Couldn't read {device}:{port}'s rates: {error}") from None
        if step is None:
            return [
                Rate(start=start.timestamp(), end=at.timestamp(), seconds=(at - start).total_seconds(), in_bps=in_bps,
                     out_bps=out_bps, peak_in_bps=in_bps, peak_out_bps=out_bps, in_errors=in_errors,
                     out_errors=out_errors, in_discards=in_discards, out_discards=out_discards, flaps=flaps,
                     speed_bps=speed_bps)
                for start, at, in_bps, out_bps, in_errors, out_errors, in_discards, out_discards, flaps, speed_bps in rows
            ]
        found = []
        for (start, at, seconds, in_bits, out_bits, peak_in, peak_out, in_errors, out_errors, in_discards, out_discards,
             flaps, intervals, flaps_counted, speed_bps) in rows:
            found.append(Rate(
                start=start.timestamp(), end=at.timestamp(), seconds=float(seconds), in_bps=in_bits / float(seconds),
                out_bps=out_bits / float(seconds), peak_in_bps=peak_in, peak_out_bps=peak_out, in_errors=int(in_errors),
                out_errors=int(out_errors), in_discards=int(in_discards), out_discards=int(out_discards),
                # A port that doesn't count flaps in every interval has no count for the step.
                flaps=int(flaps) if flaps_counted == intervals else None,
                speed_bps=None if speed_bps is None else int(speed_bps),
            ))
        return found

    async def queue_rates(self, device: str, port: str, since: float, step: int | None = None) -> list[QueueRate]:
        from psycopg import Error

        check_step(step)
        values: dict[str, Any] = {"device": device, "port": port}
        where = "device = %(device)s AND interface = %(port)s"
        names = ", ".join(QUEUE_COUNTERS)
        if step is None:
            query = (
                f"SELECT queue, start, at, extract(epoch FROM at - start), {names} FROM queue_rates "
                f"WHERE {where} AND at > %(since)s ORDER BY at, queue"
            )
            values["since"] = timestamp(since)
        else:
            view = QUEUE_ROLLUP_VIEWS[max(rollup for rollup in QUEUE_ROLLUP_VIEWS if step % rollup == 0)][0]
            query = (
                f"SELECT queue, {QUEUE_OF_ROLLUPS} FROM {view} WHERE {where} AND bucket >= %(begin)s "
                "GROUP BY queue, time_bucket(make_interval(secs => %(step)s), bucket, origin => %(origin)s) "
                "ORDER BY 3, 1"
            )
            values.update(begin=timestamp(first_step(since, step)), step=step, origin=timestamp(0))
        try:
            async with self._ready().connection() as connection:
                rows = await (await connection.execute(query, values)).fetchall()
        except Error as error:
            raise StoreError(f"Couldn't read {device}:{port}'s queues: {error}") from None
        return [
            QueueRate(device=device, interface=port, queue=queue, start=start.timestamp(), end=at.timestamp(),
                      seconds=float(seconds), **{name: int(value) for name, value in zip(QUEUE_COUNTERS, counts)})
            for queue, start, at, seconds, *counts in rows
        ]

    async def queues(self, device: str, port: str) -> dict[str, list[str]]:
        from psycopg import Error

        query = "SELECT queue, forwarding_classes FROM interface_queues WHERE device = %s AND interface = %s"
        try:
            async with self._ready().connection() as connection:
                rows = await (await connection.execute(query, (device, port))).fetchall()
        except Error as error:
            raise StoreError(f"Couldn't read {device}:{port}'s queues: {error}") from None
        return {queue: list(classes) for queue, classes in rows}


async def check_store(store: Store) -> None:
    """Open a store and close it again, so one that can't be used is found at startup. Raises StoreError."""
    await store.open()
    await store.close()


def open_store(url: str | None) -> Store:
    """The store a --store option names: memory (the default), or a postgresql:// URL for TimescaleDB."""
    if url is None or url == "memory":
        return MemoryStore()
    if url.startswith(("postgresql://", "postgres://")):
        try:
            import psycopg  # noqa: F401
        except ImportError:
            raise StoreError("The TimescaleDB store needs psycopg: pip install 'netgpt[store]'.") from None
        return TimescaleStore(url)
    raise StoreError(f"--store takes memory or a postgresql:// URL, not {url!r}.")
