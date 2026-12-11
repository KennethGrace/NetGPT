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
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel

# The tables the poller reads every poll and the store keeps when they change. interfaces comes before routes,
# since the network instances whose routes are read are the ones the interfaces are in.
HISTORY: tuple[str, ...] = ("lldp_neighbors", "interfaces", "routes", "ospf_neighbors", "ospf_interfaces", "bgp_sessions")

# The --no-history option, for netgpt-mcp, netgpt-chat, and netgpt-engine.
HISTORY_HELP = (
    "Read no tables while polling. By default each poll reads every device's LLDP neighbors, interfaces, routes, OSPF, "
    "and BGP beside its counters, and the store keeps each table again whenever it changes, so NetGPT can say what "
    "changed and when."
)

# Fields that change on every read with nothing happening, so they are left out of what is kept and compared.
VOLATILE: dict[str, frozenset[str]] = {"ospf_neighbors": frozenset({"dead_seconds", "uptime_seconds"})}

# What names a row in each table, within one device's: a row whose name is in both snapshots changed if any other
# field did, where one whose name is only in one came or went. A table not named here is named by its whole row.
KEYS: dict[str, tuple[str, ...]] = {
    "interfaces": ("name",),
    "routes": ("network_instance", "prefix", "protocol"),
    "ospf_neighbors": ("network_instance", "interface", "router_id"),
    "ospf_interfaces": ("network_instance", "interface"),
    "bgp_sessions": ("network_instance", "peer_address"),
}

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
