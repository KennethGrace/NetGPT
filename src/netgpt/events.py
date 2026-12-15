"""
The events module says what happened on the network that an engineer would want to
know without asking for it, worked out from what the poller keeps: each port's
counters, read every poll, and with history, the devices' tables. An Event is one
thing that happened: the reading that first showed it, the reading before it that
didn't, the reading that showed it over (none while it goes on), and the readings
themselves, a sentence each.

- port_down: a port read up, then not.
- flapped: a port went down and came back between two polls that both read it up,
  which only its count of link changes shows.
- busy: a port carried more than BUSY of its speed one way, over a poll.
- errors: a port counted errors one way in more than one poll, no further apart than
  APART. One errored poll is a blip. A platform's queue drops counted among its
  output errors (SR Linux's) are taken out, as the traffic does: they are discards.
  Where a platform counts more than damaged packets among its input errors (SR Linux
  counts the packets it had no route for), the event says so: a network cut off shows
  as errors where its traffic arrives.
- loss: one end of a cable sent more than the other counted arriving, beyond the two
  ends' margin, over the RECENT_LOSS before each of LOSS_POLLS polls in a row: what
  the page's map warns of, measured at every poll. Lost packets stay lost, so a real
  loss stays past the margin until it leaves the window; one gone at the next poll was
  the two ends' counters read moments apart, which the next poll counted arriving.
- adjacency_down: an OSPF neighbor that was full and isn't, or a BGP session that was
  established and isn't.
- unreachable: a device whose every table failed to read at one poll, with the same
  error: it couldn't be reached at all.
- restarted: a device that says it started again.

A change of state (a port, an adjacency) is an event only if NetGPT saw it change: a
port down from the first reading may be one nobody uses. A measure past its
threshold (busy, errors, loss) is one however early it began, and an earliest of
null says it was already past it at the window's first reading. Discards aren't
events: a router discards for many reasons, and the WAN lab's healthy ports count
dozens an hour.

Events are worked out again from what is kept whenever they are asked for, as the
tables' changes are, so every face gets the same ones, and a store that keeps its
polls keeps them across a restart. The counters are read poll by poll, so the window
reaches back at most MOST_POINTS polls.

event_lines is what the model reads of them in list_devices: what is going on, and
what was over lately, a sentence each with when.
"""

from __future__ import annotations

import itertools
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, Field

from netgpt.history import HISTORY, RECENT_CHANGES, Row, Snapshot, ago, canonical, clock, key_of, normal, row_name
from netgpt.primitives import RecentLoss
from netgpt.statistics import LACP_PER_SECOND, RECENT_LOSS, Packets, Poller, packets, paired, poll_by_poll, recent_loss, speed_name
from netgpt.store import Rate, Sample, rate

# A port carrying more than this share of its speed one way, over a poll, is busy.
BUSY = 0.8
# Errors in two polls no further apart than this, in seconds, are one run of them; a run with none this long is over.
APART = RECENT_LOSS
# A run of errors is an event once errors are counted in this many of its polls.
ERROR_POLLS = 2
# A cable's loss is an event once this many polls in a row measured it past the margin. On the healthy WAN lab, polled
# every 10 seconds, one poll measured 0.531% against a margin of 0.49%, and the next poll was back under it.
LOSS_POLLS = 2
# A device that says it started later than it said before, by more than this many seconds, restarted. Some platforms
# work out when they started from their uptime, which can move by a second or two between reads.
RESTART_TOLERANCE = 60.0
# The state an adjacency is up in, by the table it is read from.
UP_STATES: dict[str, str] = {"ospf_neighbors": "full", "bgp_sessions": "established"}
# How a direction is said of a port's traffic and errors.
WAYS: dict[str, str] = {"in": "arriving", "out": "sending"}

EventKind = Literal["port_down", "flapped", "busy", "errors", "loss", "adjacency_down", "unreachable", "restarted"]


class Event(BaseModel):
    """
    Something that happened on the network, as NetGPT found it in what it polls: a
    change, or a measure past its threshold, between two readings.
    """

    kind: EventKind = Field(
        description="port_down, flapped (down and back up between two polls), busy (more than 80% of the port's speed one "
        "way), errors (counted in more than one poll), loss (a cable losing more than its margin), adjacency_down (an OSPF "
        "neighbor that left full, or a BGP session that left established), unreachable, or restarted."
    )
    device: str = Field(description="The device it happened on: for a cable's loss, the end that sent what was lost.")
    interface: str | None = Field(
        description="The port or interface it is about, if any: for an adjacency, the device's interface that heard the neighbor."
    )
    direction: Literal["in", "out"] | None = Field(
        description="Which way, for a port's traffic or errors: in, arriving at the port, or out, sent from it. A cable's "
        "loss is out from device."
    )
    far_end: str | None = Field(
        description="For a cable's loss, the cable's other end as device:port, which counted less arriving than device sent."
    )
    subject: str = Field(description="What it is about, in words, for example OSPF neighbor 10.0.0.2 on ethernet-1/1.0.")
    earliest: float | None = Field(
        description="The last reading before it that showed things as they were, in seconds since the epoch; null if it "
        "was already so at the first reading NetGPT has."
    )
    began: float = Field(description="The first reading that showed it: it began between earliest and began.")
    ended: float | None = Field(
        description="The first reading that showed it over; null while it goes on. A restart is over when it is seen."
    )
    says: str = Field(description="The event in a sentence.")
    evidence: list[str] = Field(description="The readings that showed it, a sentence each, with their times on UTC's clock.")


class Events(BaseModel):
    """What happened on the network over a window, worked out from what NetGPT polls, oldest first."""

    minutes: float = Field(description="How far back the window reaches.")
    begins: float | None = Field(
        description="When what NetGPT polled begins, in seconds since the epoch, if inside the window: nothing before it is "
        "known. null when it reaches back past the window."
    )
    events: list[Event]


@dataclass(frozen=True)
class Interval:
    """One port's traffic between two of its samples."""

    before: Sample
    after: Sample
    rate: Rate

    @property
    def start(self) -> float:
        return self.before.at

    @property
    def end(self) -> float:
        return self.after.at


def is_up(state: str | None) -> bool | None:
    """Whether an oper state is up, or None when the device didn't say."""
    return None if state is None else state.lower() == "up"


def intervals(samples: Sequence[Sample], since: float, longest: float) -> list[Interval]:
    """Each measurable interval between a port's samples that ends after a moment, oldest first."""
    return [
        Interval(earlier, later, found)
        for earlier, later in itertools.pairwise(samples)
        if later.at > since and (found := rate(earlier, later, longest)) is not None
    ]


def runs(flags: Sequence[bool], spans: Sequence[tuple[float, float]], apart: float | None) -> list[tuple[int, int]]:
    """
    The first and last index of each run of flagged spans: flagged spans one after
    another, or with apart, flagged spans whose gap is no more than apart seconds.
    """
    found: list[tuple[int, int]] = []
    for index, flagged in enumerate(flags):
        if not flagged:
            continue
        if found:
            first, last = found[-1]
            if (index == last + 1) if apart is None else (spans[index][0] - spans[last][1] <= apart):
                found[-1] = (first, index)
                continue
        found.append((index, index))
    return found


def timing(
    spans: Sequence[tuple[float, float]], first: int, last: int, now: float, apart: float | None
) -> tuple[float | None, float, float | None]:
    """
    A run's earliest, began, and ended. A condition (apart None) is over at the first
    reading after it; something that recurs (apart) is over once apart seconds pass
    without it, at the first reading that counted none.
    """
    earliest = spans[first][0] if first > 0 else None
    began = spans[first][1]
    after = spans[last + 1][1] if last + 1 < len(spans) else None
    if apart is None:
        return earliest, began, after
    if spans[last][1] > now - apart:
        return earliest, began, None
    return earliest, began, after if after is not None else spans[last][1]


def went_down(device: str, port: str, samples: Sequence[Sample], since: float, now: float) -> list[Event]:
    """Each time a port read up and then not, after a moment, and when it read up again."""
    found: list[Event] = []
    last: Sample | None = None
    opened: tuple[Sample, Sample] | None = None

    def event(before: Sample, after: Sample, back: Sample | None) -> Event:
        state = after.counters.oper_state
        evidence = [f"{device} read {port} up at {clock(before.at, now)} UTC, and {state} at {clock(after.at, now)} UTC."]
        if back is not None:
            evidence.append(f"It read {port} up again at {clock(back.at, now)} UTC.")
        return Event(
            kind="port_down", device=device, interface=port, direction=None, far_end=None, subject=f"{device}:{port}",
            earliest=before.at, began=after.at, ended=back.at if back else None,
            says=f"{device}'s {port} went down" + (", and came back up" if back else f", and is still {state}"),
            evidence=evidence,
        )

    for sample in samples:
        up = is_up(sample.counters.oper_state)
        if up is None:
            continue
        if last is not None:
            if is_up(last.counters.oper_state) and not up and sample.at > since:
                opened = (last, sample)
            elif up and opened is not None:
                found.append(event(*opened, sample))
                opened = None
        last = sample
    if opened is not None:
        found.append(event(*opened, None))
    return found


def flapped(device: str, port: str, spans: Sequence[Interval], now: float) -> list[Event]:
    """Each run of polls between which a port's link went down and came back, read up at both ends."""
    flags = [
        bool(found.rate.flaps) and bool(is_up(found.before.counters.oper_state)) and bool(is_up(found.after.counters.oper_state))
        for found in spans
    ]
    times = [(found.start, found.end) for found in spans]
    events = []
    for first, last in runs(flags, times, APART):
        earliest, began, ended = timing(times, first, last, now, APART)
        flapping = [found for found, flagged in zip(spans[first : last + 1], flags[first : last + 1]) if flagged]
        changes = sum(found.rate.flaps or 0 for found in flapping)
        evidence = [
            f"Between {clock(found.start, now)} and {clock(found.end, now)} UTC, its link changed state "
            f"{found.rate.flaps} time{'s' if found.rate.flaps != 1 else ''}, and it read up at both."
            for found in flapping[:1] + flapping[1:][-1:]
        ]
        events.append(Event(
            kind="flapped", device=device, interface=port, direction=None, far_end=None, subject=f"{device}:{port}",
            earliest=earliest, began=began, ended=ended,
            says=f"{device}'s {port} went down and came back up between polls ({changes} link changes in "
            f"{len(flapping)} poll{'s' if len(flapping) != 1 else ''})",
            evidence=evidence,
        ))
    return events


def busy(device: str, port: str, spans: Sequence[Interval], now: float) -> list[Event]:
    """Each run of polls over which a port carried more than BUSY of its speed one way."""
    times = [(found.start, found.end) for found in spans]
    events = []
    for direction in ("in", "out"):
        shares = [
            (found.rate.in_bps if direction == "in" else found.rate.out_bps) / found.rate.speed_bps
            if found.rate.speed_bps else None
            for found in spans
        ]
        flags = [share is not None and share > BUSY for share in shares]
        for first, last in runs(flags, times, None):
            earliest, began, ended = timing(times, first, last, 0.0, None)
            peak = max(range(first, last + 1), key=lambda index: shares[index] or 0.0)
            speed = speed_name(spans[peak].rate.speed_bps)

            def reading(index: int) -> str:
                found = spans[index]
                bps = found.rate.in_bps if direction == "in" else found.rate.out_bps
                return (
                    f"Over the poll ending {clock(found.end, now)} UTC, {device}:{port} was {WAYS[direction]} "
                    f"{bps / 1e6:.1f} Mbit/s, {100 * (shares[index] or 0):.1f}% of its {speed}."
                )

            events.append(Event(
                kind="busy", device=device, interface=port, direction=direction, far_end=None, subject=f"{device}:{port}",
                earliest=earliest, began=began, ended=ended,
                says=f"{device}'s {port} was busier than {BUSY:.0%} of its {speed} {WAYS[direction]}: at most "
                f"{100 * (shares[peak] or 0):.0f}%",
                evidence=[reading(index) for index in dict.fromkeys((first, peak))],
            ))
    return events


def errors(
    device: str, port: str, spans: Sequence[Interval], now: float, dropped: dict[float, int], include: str | None = None,
) -> list[Event]:
    """
    Each run of polls in which a port counted errors one way, in at least ERROR_POLLS
    of them: output errors less the queue drops its platform counts among them. A run
    going on says when its last errors were counted. include is what the platform
    counts among its input errors besides damaged packets, which an input run says.
    """
    times = [(found.start, found.end) for found in spans]
    events = []
    for direction in ("in", "out"):
        counts = [
            found.rate.in_errors if direction == "in" else max(0, found.rate.out_errors - dropped.get(found.end, 0))
            for found in spans
        ]
        flags = [count > 0 for count in counts]
        for first, last in runs(flags, times, APART):
            polls = sum(flags[first : last + 1])
            if polls < ERROR_POLLS:
                continue
            earliest, began, ended = timing(times, first, last, now, APART)
            total = sum(counts[first : last + 1])
            named = "input" if direction == "in" else "output"
            says = f"{device}'s {port} counted {total:,} {named} errors in {polls} polls"
            if ended is None:
                # A run goes on until APART passes with no errors, so when the last were counted tells a port still
                # counting them from one that has stopped.
                says += f", the last of them {ago(now - spans[last].end)}"
            if direction == "in" and include is not None:
                says += f"; {device} counts {include} among its input errors, not only damaged packets"
            errored = [index for index in range(first, last + 1) if flags[index]]
            evidence = [
                f"Between {clock(spans[index].start, now)} and {clock(spans[index].end, now)} UTC, {device}:{port} counted "
                f"{counts[index]:,} {named} error{'s' if counts[index] != 1 else ''}."
                for index in dict.fromkeys((errored[0], errored[-1]))
            ]
            events.append(Event(
                kind="errors", device=device, interface=port, direction=direction, far_end=None, subject=f"{device}:{port}",
                earliest=earliest, began=began, ended=ended,
                says=says,
                evidence=evidence,
            ))
    return events


def port_events(
    device: str, port: str, samples: Sequence[Sample], since: float, now: float, longest: float,
    dropped: dict[float, int] | None = None, include: str | None = None,
) -> list[Event]:
    """
    What happened on one port after a moment, from its samples: going down, flapping, busy, and errors, where include
    is what its platform counts among its input errors besides damaged packets.
    """
    spans = intervals(samples, since, longest)
    return [
        *went_down(device, port, samples, since, now),
        *flapped(device, port, spans, now),
        *busy(device, port, spans, now),
        *errors(device, port, spans, now, dropped or {}, include),
    ]


def loss_events(
    sender: tuple[str, str],
    receiver: tuple[str, str],
    sent: Sequence[Packets],
    received: Sequence[Packets],
    now: float,
    uncounted: float = 0.0,
) -> list[Event]:
    """
    Each run of at least LOSS_POLLS polls at which one end of a cable had sent more than
    the other counted arriving, beyond their margin, over the RECENT_LOSS before the
    poll: the measure the page's map warns of, taken at every poll. uncounted is the
    packets a second the receiver may leave uncounted (an aggregate member's LACP).
    """
    pairs = paired(sent, received)
    measures: list[RecentLoss] = []
    for index, (one, _) in enumerate(pairs):
        # The same window the traffic's recent loss is: the intervals most of which fall in the last RECENT_LOSS.
        latest = [pair for pair in pairs[: index + 1] if (pair[0].start + pair[0].end) / 2 >= one.end - RECENT_LOSS]
        measures.append(recent_loss(latest, uncounted))
    flags = [measure.percent > measure.margin_percent for measure in measures]
    times = [(one.start, one.end) for one, _ in pairs]
    near, far = f"{sender[0]}:{sender[1]}", f"{receiver[0]}:{receiver[1]}"

    def reading(index: int) -> str:
        measure = measures[index]
        return (
            f"Over the {measure.minutes:g} minutes to {clock(times[index][1], now)} UTC, {measure.lost:,} of the "
            f"{measure.sent:,} packets {near} sent never arrived at {far}: {measure.percent:g}%, give or take "
            f"{measure.margin_percent:g}%."
        )

    events = []
    for first, last in runs(flags, times, None):
        if last - first + 1 < LOSS_POLLS:
            continue
        earliest, began, ended = timing(times, first, last, now, None)
        worst = max(range(first, last + 1), key=lambda index: measures[index].percent)
        events.append(Event(
            kind="loss", device=sender[0], interface=sender[1], direction="out", far_end=far,
            subject=f"the cable from {near} to {far}", earliest=earliest, began=began, ended=ended,
            says=f"{far} counted fewer packets arriving than {near} sent, beyond what their counters could account for: "
            f"up to {measures[worst].percent:g}% lost",
            evidence=[reading(index) for index in dict.fromkeys((worst, last))],
        ))
    return events


def keyed(table: str, rows: Sequence[Row] | None) -> dict[str, Row]:
    """A table's rows by what names each."""
    return {canonical(normal(key_of(table, row))): row for row in rows or []}


def in_state(row: Row | None, state: str) -> bool:
    """Whether a row is in a state, however the device capitalized it."""
    return row is not None and str(row.get("state", "")).lower() == state


def adjacencies(device: str, table: str, series: Sequence[Snapshot], since: float, now: float) -> list[Event]:
    """
    Each adjacency in a device's table (OSPF neighbors, BGP sessions) that was up and
    then wasn't, after a moment, and when it was up again. A read that failed is a gap,
    so the change is between the reads on either side of it.
    """
    up = UP_STATES[table]
    found: list[Event] = []
    opened: dict[str, tuple[Snapshot, Snapshot, Row, Row | None]] = {}

    def event(read: Snapshot, kept: Snapshot, before: Row, after: Row | None, back: Snapshot | None) -> Event:
        subject = row_name(table, before)
        then = "without it" if after is None else str(after.get("state"))
        evidence = [f"{device}'s {table} read it {up} at {clock(read.seen, now)} UTC, and {then} at {clock(kept.at, now)} UTC."]
        if back is not None:
            evidence.append(f"It read {up} again at {clock(back.at, now)} UTC.")
        now_is = "gone" if after is None else str(after.get("state"))
        return Event(
            kind="adjacency_down", device=device, interface=before.get("interface"), direction=None, far_end=None,
            subject=subject, earliest=read.seen, began=kept.at, ended=back.at if back else None,
            says=f"{device}'s {subject} was {up}, then {now_is}" + (f", until it was {up} again" if back else ""),
            evidence=evidence,
        )

    read: Snapshot | None = None
    for kept in series:
        if kept.error is not None:
            continue
        if read is not None and kept.digest != read.digest and kept.at > since:
            before, after = keyed(table, read.rows), keyed(table, kept.rows)
            for key, row in before.items():
                if in_state(row, up) and not in_state(after.get(key), up) and key not in opened:
                    opened[key] = (read, kept, row, after.get(key))
            for key in [key for key in opened if in_state(after.get(key), up)]:
                found.append(event(*opened.pop(key), kept))
        read = kept
    found.extend(event(*value, None) for value in opened.values())
    return found


def started(row: Row) -> datetime | None:
    """When a device's system row says it started."""
    booted = row.get("booted")
    if not booted:
        return None
    stamp = datetime.fromisoformat(str(booted))
    return stamp if stamp.tzinfo is not None else stamp.replace(tzinfo=UTC)


def restarts(device: str, series: Sequence[Snapshot], since: float, now: float) -> list[Event]:
    """Each time a device said it started later than it had said before, after a moment."""
    found: list[Event] = []
    read: Snapshot | None = None
    for kept in series:
        if kept.error is not None:
            continue
        if read is not None and kept.digest != read.digest and kept.at > since:
            before, after = (read.rows or [{}])[0], (kept.rows or [{}])[0]
            then, booted = started(before), started(after)
            if then is not None and booted is not None and (booted - then).total_seconds() > RESTART_TOLERANCE:
                software = [" ".join(str(part) for part in (row.get("os"), row.get("version")) if part) for row in (before, after)]
                upgraded = f", and its software went from {software[0]} to {software[1]}" if software[0] != software[1] else ""
                found.append(Event(
                    kind="restarted", device=device, interface=None, direction=None, far_end=None, subject=device,
                    earliest=read.seen, began=kept.at, ended=kept.at,
                    says=f"{device} restarted: it says it started at {booted:%Y-%m-%d %H:%M:%S} UTC{upgraded}",
                    evidence=[
                        f"Read at {clock(read.seen, now)} UTC, {device} said it started at {then:%Y-%m-%d %H:%M:%S} UTC; read at "
                        f"{clock(kept.at, now)} UTC, at {booted:%Y-%m-%d %H:%M:%S} UTC."
                    ],
                ))
        read = kept
    return found


def unreachable(device: str, tables: dict[str, list[Snapshot]], now: float) -> list[Event]:
    """
    Each time a device couldn't be read at all: when a poll failed every table it had
    answered with the same error, and when it answered again. One table that fails on
    its own (a feature that is off, say) is that table's error, not the device's.
    """
    failed: dict[tuple[float, str], list[Snapshot]] = {}
    for series in tables.values():
        for kept in series:
            if kept.error is not None:
                failed.setdefault((kept.at, kept.error), []).append(kept)
    whole = sorted(
        (at, error, max(kept.seen for kept in kept_list))
        for (at, error), kept_list in failed.items() if len(kept_list) >= min(2, len(tables))
    )
    good = [kept for series in tables.values() for kept in series if kept.error is None]
    found: list[Event] = []
    index = 0
    while index < len(whole):
        began, error, seen = whole[index]
        said = [error]
        # Failures one after another with no good read between are one time it couldn't be reached.
        while index + 1 < len(whole) and not any(seen < kept.at <= whole[index + 1][0] for kept in good):
            index += 1
            seen = max(seen, whole[index][2])
            said.append(whole[index][1])
        index += 1
        earliest = max((kept.seen for kept in good if kept.seen <= began), default=None)
        back = min((kept.at for kept in good if kept.at > seen), default=None)
        evidence = [f"Every table NetGPT reads of {device} failed from {clock(began, now)} UTC: {said[0]}"]
        evidence.extend(f"Then: {error}" for error in dict.fromkeys(said[1:]))
        if back is not None:
            evidence.append(f"It answered again at {clock(back, now)} UTC.")
        found.append(Event(
            kind="unreachable", device=device, interface=None, direction=None, far_end=None, subject=device,
            earliest=earliest, began=began, ended=back,
            # The line the model reads ends the sentence: an error's own period would end it twice.
            says=f"{device} couldn't be read"
            + (", until it answered again" if back is not None else f": {said[-1].rstrip('.')}"),
            evidence=evidence,
        ))
    return found


def table_events(snapshots: Sequence[Snapshot], since: float, now: float) -> list[Event]:
    """What the history of the devices' tables shows happened: adjacencies lost, devices unreachable or restarted."""
    by_device: dict[str, dict[str, list[Snapshot]]] = {}
    for kept in snapshots:
        by_device.setdefault(kept.device, {}).setdefault(kept.table, []).append(kept)
    found: list[Event] = []
    for device, tables in by_device.items():
        for table in UP_STATES:
            found.extend(adjacencies(device, table, tables.get(table, []), since, now))
        found.extend(restarts(device, tables.get("system", []), since, now))
        found.extend(unreachable(device, tables, now))
    return found


async def happened(
    poller: Poller,
    minutes: float,
    cables: dict[tuple[str, str], tuple[str, str]],
    bundled: Collection[tuple[str, str]] = (),
) -> Events:
    """
    What happened over the last minutes, as far back as the counters are read poll by
    poll and the store keeps them: on every polled port, on each of the cables, (device,
    port) to the same at the cable's other end, allowing for LACP where either end is a
    member of an aggregate (bundled), and with history, in the tables. Raises StoreError
    if the store can't say.
    """
    now = poller.now()
    seconds = min(minutes * 60, poll_by_poll(poller.interval), poller.reach)
    since = now - seconds
    found: list[Event] = []
    read: dict[tuple[str, str], list[Sample]] = {}
    for device, port in await poller.ports():
        samples = read[(device, port)] = await poller.store.samples(device, port, since)
        dropped = await poller.dropped_in_errors(device, port, since)
        found.extend(port_events(device, port, samples, since, now, poller.longest, dropped, poller.in_errors_include(device)))
    for near, far in cables.items():
        if read.get(near) and read.get(far):
            sent = packets(read[near], poller.longest, poller.errors_left_out(near[0]))
            received = packets(read[far], poller.longest, poller.errors_left_out(far[0]))
            uncounted = LACP_PER_SECOND if near in bundled or far in bundled else 0.0
            found.extend(loss_events(near, far, sent, received, now, uncounted))
    firsts = [samples[0].at for samples in read.values() if samples]
    if poller.history:
        snapshots = await poller.store.snapshots(since, tables=HISTORY)
        found.extend(table_events(snapshots, since, now))
        firsts.extend(kept.at for kept in snapshots)
    begins = min(firsts, default=now)
    found.sort(key=lambda event: (event.began, event.device, event.kind))
    return Events(minutes=seconds / 60, begins=begins if begins > since else None, events=found)


def event_lines(events: Sequence[Event], now: float, within: float = RECENT_CHANGES) -> list[str]:
    """
    What is going on, as the model reads it first in list_devices: each event still
    going on, the earliest begun first, then each over in the last within seconds, the
    latest over last, a sentence each with when, on UTC's clock as the changes give it.
    An event already so at the first reading looked at says so, rather than when.
    """
    def began(event: Event) -> str:
        if event.earliest is None:
            return f"began before {clock(event.began, now)} UTC, the earliest reading NetGPT looked at"
        return f"began {ago(now - event.began)}, between {clock(event.earliest, now)} and {clock(event.began, now)} UTC"

    lines = [f"Going on, {began(event)}: {event.says}."
             for event in sorted((event for event in events if event.ended is None), key=lambda event: event.began)]
    over = sorted(
        (event for event in events if event.ended is not None and now - event.ended <= within),
        key=lambda event: (event.ended or 0.0, event.began),
    )
    for event in over:
        ended = event.ended or now
        if event.kind == "restarted":
            # A restart is over when it is seen: when it happened is all there is to say.
            when = began(event).removeprefix("began ")
            lines.append(f"{when[:1].upper()}{when[1:]}: {event.says}.")
        else:
            lines.append(f"Ended {ago(now - ended)}, by {clock(ended, now)} UTC (it {began(event)}): {event.says}.")
    return lines
