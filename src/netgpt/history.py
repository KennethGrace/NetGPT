"""
The history module is what NetGPT keeps of the tables it reads, so that it can say
what changed and when. Each poll, the poller reads every device's tables (HISTORY)
beside its counters, and the store keeps a device's table again only when it reads
differently from the last time: a Snapshot is one device's table as it read from one
moment to another. A field that changes on every read with nothing happening (a
neighbor's dead timer counting down, its uptime counting up) is left out, so it
doesn't make every read a change. A device that couldn't be read is a snapshot of
its error: a gap in what is known, not a change in its table.

differences() compares two snapshots of one table row by row, by what names a row
(KEYS): the rows that came, the rows that went, and the fields that changed.
changes_in() walks a window's snapshots for every change in it and every gap, and
each change becomes a TableChange, a record of it with the change in a sentence:
what the model reads beside a table's rows, and what the changes tool tells.
"""

from __future__ import annotations

import hashlib
import ipaddress
import itertools
import json
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

# The tables the poller reads every poll and the store keeps when they change. interfaces comes before routes,
# since the network instances whose routes are read are the ones the interfaces are in. system is what each device
# says about itself: its model and version, and when it started, so a restart or an upgrade is a change.
HISTORY: tuple[str, ...] = (
    "lldp_neighbors", "interfaces", "routes", "ospf_neighbors", "ospf_interfaces", "bgp_sessions", "system"
)

# The --no-history option, for netgpt-mcp, netgpt-chat, and netgpt-engine.
HISTORY_HELP = (
    "Read no tables while polling. By default each poll reads every device's LLDP neighbors, interfaces, routes, OSPF, "
    "BGP, and what it says about itself (its model, version, and when it started) beside its counters, and the store keeps each table again whenever it changes, so NetGPT can say what "
    "changed and when."
)

# Fields that change on every read with nothing happening, so they are left out of what is kept and compared.
VOLATILE: dict[str, frozenset[str]] = {
    "ospf_neighbors": frozenset({"dead_seconds", "uptime_seconds"}), "system": frozenset({"uptime_seconds"}),
}

# What names a row in each table, within one device's: a row whose name is in both snapshots changed if any other
# field did, where one whose name is only in one came or went. A table not named here is named by its whole row.
KEYS: dict[str, tuple[str, ...]] = {
    "interfaces": ("name",),
    "routes": ("network_instance", "prefix", "protocol"),
    "ospf_neighbors": ("network_instance", "interface", "router_id"),
    "ospf_interfaces": ("network_instance", "interface"),
    "bgp_sessions": ("network_instance", "peer_address"),
    # One row a device, which changes rather than coming and going.
    "system": ("device",),
}

# How far back a table's answer says what changed in its rows: back past the start of a problem someone is
# asking about now.
RECENT_CHANGES = 15 * 60.0

Row = dict[str, Any]


def normal(value: Any) -> Any:
    """A value in one form however a device ordered it: each list sorted, so two reads that differ only in order match."""
    if isinstance(value, dict):
        return {name: normal(item) for name, item in value.items()}
    if isinstance(value, list):
        return sorted((normal(item) for item in value), key=canonical)
    return value


def canonical(value: Any) -> str:
    """A value as compact JSON with its keys sorted: equal values, equal text."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def stable(table: str, rows: Sequence[BaseModel]) -> list[Row]:
    """A table's rows as they are kept: JSON values without the fields that change on every read, in a fixed order."""
    left_out = VOLATILE.get(table, frozenset())
    kept = [{name: value for name, value in row.model_dump(mode="json").items() if name not in left_out} for row in rows]
    return sorted(kept, key=lambda row: canonical(normal(row)))


def digest(rows: Sequence[Row]) -> str:
    """A name for a table's rows that two reads share exactly when nothing in them differs but the order."""
    return hashlib.sha256(canonical(normal(list(rows))).encode()).hexdigest()


@dataclass(frozen=True)
class Snapshot:
    """
    One device's table as it read from at to seen (seconds since the epoch): its
    rows, or the error reading it failed with. digest names the rows, and is None for
    an error. A store leaves the rows out (None) where only the digest is needed.
    """

    device: str
    table: str
    at: float
    seen: float
    digest: str | None
    rows: list[Row] | None = None
    error: str | None = None


@dataclass(frozen=True)
class RowChange:
    """One row of a table that came, went, or changed between two snapshots, and the fields that differ."""

    kind: Literal["added", "removed", "changed"]
    key: Row
    before: Row | None
    after: Row | None
    fields: tuple[str, ...] = ()


def key_of(table: str, row: Row) -> Row:
    """What names a row in its table: its KEYS fields, or the whole row."""
    names = KEYS.get(table)
    return {name: row.get(name) for name in names} if names else row


def differences(table: str, before: Sequence[Row], after: Sequence[Row]) -> list[RowChange]:
    """
    How one device's table changed from one snapshot's rows to another's: each row
    that went, each that came, and each that changed, in the order of what names them.
    Where several rows share a name (two routes to one prefix from one protocol, say),
    each row of them that isn't in the other snapshot came or went.
    """

    def grouped(rows: Sequence[Row]) -> dict[str, list[Row]]:
        groups: dict[str, list[Row]] = {}
        for row in rows:
            groups.setdefault(canonical(normal(key_of(table, row))), []).append(row)
        return groups

    old, new = grouped(before), grouped(after)
    found: list[RowChange] = []
    for name in sorted(old.keys() | new.keys()):
        earlier, later = old.get(name, []), new.get(name, [])
        if len(earlier) == 1 and len(later) == 1:
            one, other = earlier[0], later[0]
            fields = tuple(field for field in dict.fromkeys([*one, *other]) if normal(one.get(field)) != normal(other.get(field)))
            if fields:
                found.append(RowChange("changed", key_of(table, other), one, other, fields))
            continue
        gone = {canonical(normal(row)): row for row in earlier}
        came = {canonical(normal(row)): row for row in later}
        found.extend(RowChange("removed", key_of(table, row), row, None) for text, row in gone.items() if text not in came)
        found.extend(RowChange("added", key_of(table, row), None, row) for text, row in came.items() if text not in gone)
    return found


class FieldChange(BaseModel):
    """One field of a row that changed: what it was, and what it is."""

    field: str
    before: Any
    after: Any


class TableChange(BaseModel):
    """
    One row of a device's table that came, went, or changed, as NetGPT's history of
    the table found it: between the last time NetGPT read the table as it was before
    (earliest) and the first time it read it changed (latest).
    """

    device: str
    table: str = Field(description="The table, by the tool that reads it, such as ospf_neighbors.")
    kind: Literal["added", "removed", "changed"]
    row: str = Field(description="What names the row, for example OSPF neighbor 10.0.0.2 on ethernet-1/1.0.")
    earliest: float = Field(description="The last time NetGPT read the row as it was before, in seconds since the epoch.")
    latest: float = Field(description="The first time NetGPT read it changed: the change came between earliest and latest.")
    fields: list[FieldChange] = Field(
        description="Each field that changed, for a row that changed; empty for one that came or went."
    )
    before: dict[str, Any] | None = Field(description="The row as it was; null for a row that came.")
    after: dict[str, Any] | None = Field(description="The row as it is; null for a row that went.")
    says: str = Field(description="The change in a sentence.")


class HistoryGap(BaseModel):
    """A time NetGPT knows nothing of a device's tables. A change during it shows as one after it."""

    device: str
    start: float = Field(description="When it begins, in seconds since the epoch.")
    end: float = Field(description="When it ends: the first read after it, or the last that failed.")
    error: str | None = Field(description="Why the device couldn't be read; null when NetGPT wasn't reading it.")


class Changes(BaseModel):
    """What changed in the devices' tables over a window, from NetGPT's history of them, oldest first."""

    minutes: float = Field(description="How far back the window reaches.")
    begins: float | None = Field(
        description="When NetGPT's history of these tables begins, in seconds since the epoch, if inside the window: "
        "nothing before it is known. null when the history reaches back past the window."
    )
    changes: list[TableChange]
    gaps: list[HistoryGap]


def duration(seconds: float) -> str:
    """A length of time as people say it: 15 minutes, 3 hours, 7 days."""
    for name, size in (("day", 24 * 3600), ("hour", 3600), ("minute", 60)):
        if seconds >= size and seconds % size == 0:
            count = int(seconds // size)
            return f"{count} {name}" + ("s" if count != 1 else "")
    return f"{seconds / 60:g} minutes"


def ago(seconds: float) -> str:
    """How long ago something was, as people say it, to the nearest minute, hour, or day."""
    if seconds < 60:
        return "less than a minute ago"
    for name, size, below in (("minute", 60, 120), ("hour", 3600, 48), ("day", 24 * 3600, None)):
        count = round(seconds / size)
        if below is None or count < below:
            return f"{count} {name}{'s' if count != 1 else ''} ago"
    raise AssertionError("unreachable")


def clock(moment: float, now: float) -> str:
    """A moment on UTC's clock: the time alone on the day of now, and the date too on any other."""
    stamp, today = datetime.fromtimestamp(moment, UTC), datetime.fromtimestamp(now, UTC)
    return stamp.strftime("%H:%M:%S" if stamp.date() == today.date() else "%Y-%m-%d %H:%M:%S")


class MomentError(ValueError):
    """A moment NetGPT can't read, or one still to come."""


# How long ago, as people and models write it: 15 minutes ago, 2 hours ago, 90s.
AGO = re.compile(r"^(\d+(?:\.\d+)?)\s*(s|secs?|seconds?|m|mins?|minutes?|h|hrs?|hours?|d|days?)(?:\s+ago)?$", re.IGNORECASE)
# A time on the clock: 23:38, or 23:38:20.
CLOCK_TIME = re.compile(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?$")


def moment(text: str | None, now: float) -> float | None:
    """
    The moment text names, in seconds since the epoch, or None for now (nothing, or
    "now"). It reads how long ago (15 minutes ago), a time on UTC's clock as the
    changes give it (23:38:20: the latest such time, today's or yesterday's), or a
    date and time (2026-12-11 23:38:20, or ISO 8601 with its offset; UTC without
    one). Raises MomentError for anything else, or for a moment still to come.
    """
    said = (text or "").strip()
    if not said or said.lower() == "now":
        return None
    told = (
        f"Say how long ago (15 minutes ago), or a time on UTC's clock as the changes give it (23:38:20, or "
        f"{datetime.fromtimestamp(now, UTC):%Y-%m-%d} 23:38:20)."
    )
    plain = re.sub(r"\s*UTC$", "", said, flags=re.IGNORECASE)
    if found := AGO.match(plain):
        unit = {"s": 1, "m": 60, "h": 3600, "d": 24 * 3600}[found.group(2)[0].lower()]
        return now - float(found.group(1)) * unit
    try:
        if found := CLOCK_TIME.match(plain):
            hour, minute, second = (int(part or 0) for part in found.groups())
            today = datetime.fromtimestamp(now, UTC).replace(hour=hour, minute=minute, second=second, microsecond=0)
            at = today.timestamp()
            # A time later than now today is yesterday's.
            return at - 24 * 3600 if at > now else at
        stamp = datetime.fromisoformat(plain)
    except ValueError:
        raise MomentError(f"{said!r} isn't a moment NetGPT can read. {told}") from None
    at = (stamp if stamp.tzinfo is not None else stamp.replace(tzinfo=UTC)).timestamp()
    if at > now:
        raise MomentError(f"{said} is still to come: it is {datetime.fromtimestamp(now, UTC):%Y-%m-%d %H:%M:%S} UTC now.")
    return at


def hops(value: Any) -> str:
    """A route's next hops in words: via 10.0.0.1 on ethernet-1/1.0, or on ethernet-1/2.0 for a connected network."""
    said = []
    for hop in value or []:
        action, address, interface = hop.get("action"), hop.get("address"), hop.get("interface")
        if action == "drop":
            said.append("dropped")
        elif action == "receive":
            said.append("for the device itself")
        elif address:
            said.append(f"via {address}" + (f" on {interface}" if interface else ""))
        else:
            said.append(f"on {interface}" if interface else "nowhere")
    return " and ".join(said) or "none"


def value_text(field: str, value: Any) -> str:
    """A field's value in a sentence."""
    if field == "next_hops":
        return hops(value)
    if value is None:
        return "none"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, list):
        return ", ".join(value_text(field, item) for item in value) or "none"
    if isinstance(value, dict):
        return canonical(value)
    return str(value)


def row_name(table: str, row: Row) -> str:
    """What a row is, in words: OSPF neighbor 10.0.0.2 on ethernet-1/1.0."""
    instance = row.get("network_instance")
    within = f" in {instance}" if instance not in (None, "default") else ""
    if table == "lldp_neighbors":
        far = row.get("neighbor") or row.get("neighbor_chassis_id") or "a neighbor"
        port = f" {row['neighbor_interface']}" if row.get("neighbor_interface") else ""
        return f"LLDP neighbor {far}{port} on {row.get('interface')}"
    if table == "interfaces":
        return f"interface {row.get('name')}"
    if table == "routes":
        return f"{row.get('protocol')} route to {row.get('prefix')}{within}"
    if table == "ospf_neighbors":
        return f"OSPF neighbor {row.get('router_id')} on {row.get('interface')}{within}"
    if table == "ospf_interfaces":
        return f"OSPF interface {row.get('interface')}{within}"
    if table == "bgp_sessions":
        return f"BGP session with {row.get('peer_address')}{within}"
    if table == "system":
        return "system"
    return canonical(row)


def state_of(table: str, row: Row) -> str:
    """What matters most of a row that came or went: a neighbor's state, a route's next hops."""
    if table == "routes":
        return hops(row.get("next_hops"))
    if table in ("ospf_neighbors", "bgp_sessions"):
        return str(row.get("state"))
    if table == "ospf_interfaces":
        return f"area {row.get('area')}, cost {value_text('cost', row.get('cost'))}"
    if table == "interfaces":
        addresses = ", ".join(row.get("addresses") or [])
        return f"{row.get('oper_state') or 'state unknown'}" + (f", {addresses}" if addresses else "")
    if table == "system":
        return " ".join(str(part) for part in (row.get("os"), row.get("version")) if part)
    return ""


# Fields a device reports as it is configured, where a reader could take them for what its peer says: a change in one
# is a change to the device's own configuration, and its sentence says so. Told only "peer_as from 64500 to 64501",
# models read br2's misconfigured peer AS as carrier-a announcing another AS, and blamed carrier-a.
CONFIGURED = {("bgp_sessions", "peer_as")}


def outcome(
    table: str, kind: str, before: Row | None, after: Row | None, fields: Sequence[str], several: bool = False,
    device: str | None = None,
) -> str:
    """
    What happened to a row, as the rest of a sentence that names it: "is gone; it was
    full". Several rows that changed alike are told together: "are gone; each was ...".
    """
    state = state_of(table, after if after is not None else before or {})
    if kind == "added":
        return "appeared" + ((f", each {state}" if several else f": {state}") if state else "")
    if kind == "removed":
        return ("are gone" if several else "is gone") + (f"; {'each' if several else 'it'} was {state}" if state else "")
    said = "; ".join(
        f"{field}{f' (configured on {device})' if device and (table, field) in CONFIGURED else ''} "
        f"from {value_text(field, (before or {}).get(field))} to {value_text(field, (after or {}).get(field))}"
        for field in fields
    )
    return f"changed: {said}"


def told(device: str, table: str, change: RowChange) -> str:
    """A change to one of a device's rows in a sentence."""
    row = change.after if change.after is not None else change.before or {}
    happened = outcome(table, change.kind, change.before, change.after, change.fields, device=device)
    return f"{device}'s {row_name(table, row)} {happened}"


def network_order(prefix: str) -> tuple[int, int, int, str]:
    """Where a prefix sorts among others: by its address as a number, so 10.0.0.2/32 comes before 10.0.0.11/32."""
    try:
        network = ipaddress.ip_network(prefix, strict=False)
    except ValueError:
        return (7, 0, 0, prefix)
    return (network.version, int(network.network_address), network.prefixlen, prefix)


def listed(items: Sequence[str]) -> str:
    """Items in a sentence: a, b, and c."""
    if len(items) < 3:
        return " and ".join(items)
    return f"{', '.join(items[:-1])}, and {items[-1]}"


def told_alike(changes: Sequence[TableChange]) -> str:
    """
    A device's routes that changed alike between the same two reads, in one sentence:
    one lost neighbor takes every route through it with it, and a sentence for each
    would bury the neighbor's.
    """
    if len(changes) == 1:
        return changes[0].says
    first = changes[0]
    row = first.after if first.after is not None else first.before or {}
    instance = row.get("network_instance")
    within = f" in {instance}" if instance not in (None, "default") else ""
    prefixes = sorted((str((change.after or change.before or {}).get("prefix")) for change in changes), key=network_order)
    happened = outcome("routes", first.kind, first.before, first.after, [field.field for field in first.fields], several=True)
    return f"{first.device}'s {len(changes)} {row.get('protocol')} routes{within} to {listed(prefixes)} {happened}"


def alike(change: TableChange) -> tuple[Any, ...] | None:
    """What a route's change must share with others to be told with them; None for a change told on its own."""
    if change.table != "routes":
        return None
    row = change.after if change.after is not None else change.before or {}
    fields = [field.field for field in change.fields]
    return (
        change.device, change.earliest, change.latest, change.kind, row.get("protocol"), row.get("network_instance"),
        outcome("routes", change.kind, change.before, change.after, fields),
    )


def changes_in(
    snapshots: Sequence[Snapshot],
    since: float,
    longest: float | None = None,
    keep: Callable[[Row], bool] | None = None,
) -> tuple[list[TableChange], list[HistoryGap]]:
    """
    Every change the snapshots show after a moment, oldest first, and every gap in
    them that reaches past it: snapshots as Store.snapshots gives them, each table's
    beginning with the one current at the moment. A change is between the last read
    of the rows before it and the first read after it, however long the gap between
    them. Two reads of a table more than longest seconds apart are a gap even if
    nothing changed, since nothing was read in it. keep narrows the changes to the
    rows a question is about: a change is kept if its row was, or is, one keep takes.
    """
    found: list[TableChange] = []
    gaps: dict[tuple[str, float, float, str | None], HistoryGap] = {}
    for (device, table), series in itertools.groupby(snapshots, key=lambda kept: (kept.device, kept.table)):
        read: Snapshot | None = None
        previous: Snapshot | None = None
        for kept in series:
            if previous is not None and longest is not None and kept.at - previous.seen > longest and kept.at > since:
                unread = HistoryGap(device=device, start=previous.seen, end=kept.at, error=None)
                gaps.setdefault((device, unread.start, unread.end, None), unread)
            previous = kept
            if kept.error is not None:
                if kept.seen > since:
                    key = (device, kept.at, kept.seen, kept.error)
                    gaps.setdefault(key, HistoryGap(device=device, start=kept.at, end=kept.seen, error=kept.error))
                continue
            if read is not None and kept.digest != read.digest and kept.at > since:
                for change in differences(table, read.rows or [], kept.rows or []):
                    rows = [row for row in (change.before, change.after) if row is not None]
                    if keep is not None and not any(keep(row) for row in rows):
                        continue
                    found.append(TableChange(
                        device=device, table=table, kind=change.kind, row=row_name(table, rows[-1]), earliest=read.seen,
                        latest=kept.at,
                        fields=[FieldChange(field=field, before=(change.before or {}).get(field),
                                            after=(change.after or {}).get(field)) for field in change.fields],
                        before=change.before, after=change.after, says=told(device, table, change),
                    ))
            read = kept
    found.sort(key=lambda change: change.latest)
    return found, sorted(gaps.values(), key=lambda gap: (gap.start, gap.device))


def change_lines(changes: Sequence[TableChange], now: float) -> list[str]:
    """
    Each change as the model reads it: how long ago and between which moments, and
    what changed. A device's routes that changed alike between the same two reads
    (from one protocol, in one network instance, through the same next hops) are one
    line, where the first of them was.
    """
    together: dict[Any, list[TableChange]] = {}
    for index, change in enumerate(changes):
        together.setdefault(alike(change) or index, []).append(change)
    return [
        f"{ago(now - group[0].latest)} (between {clock(group[0].earliest, now)} and {clock(group[0].latest, now)} UTC): "
        f"{told_alike(group)}."
        for group in together.values()
    ]


def gap_lines(gaps: Sequence[HistoryGap], now: float) -> list[str]:
    """The gaps as the model reads them, the devices in one gap together."""
    together: dict[tuple[float, float, str | None], list[str]] = {}
    for gap in gaps:
        together.setdefault((gap.start, gap.end, gap.error), []).append(gap.device)
    lines = []
    for (start, end, error), devices in together.items():
        span = f"from {clock(start, now)} to {clock(end, now)} UTC"
        if error is None:
            lines.append(f"NetGPT didn't read {', '.join(devices)} {span}, so a change then shows as one after it.")
        else:
            lines.append(f"{', '.join(devices)} couldn't be read {span} ({error}), so a change then shows as one after it.")
    return lines


def describe_changes(found: Changes, now: float) -> str:
    """What the model reads of the changes tool's answer."""
    # The last hour, not the last 1 hour.
    window = duration(found.minutes * 60).removeprefix("1 ")
    lines = []
    if found.begins is not None:
        lines.append(
            f"NetGPT's history of these tables begins {ago(now - found.begins)} ({clock(found.begins, now)} UTC): nothing "
            "before it is known."
        )
    if found.changes:
        lines.append(f"What changed in these tables over the last {window}, oldest first:")
        lines.extend(f"- {line}" for line in change_lines(found.changes, now))
    else:
        lines.append(f"Nothing changed in these tables over the last {window}.")
    lines.extend(gap_lines(found.gaps, now))
    return "\n".join(lines)
