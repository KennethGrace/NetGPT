"""
The evidence module checks NetGPT's tools with no model in the loop. For each fault,
it breaks the lab as the game does, makes the tool calls the complaint would lead an
engineer to make (the fault's gremlin.Evidence), and checks that each fact that
decides the fault is in what the tools answer, as the model reads it, and that the
healthy lab said nothing like it: a fact the lab tells whole or broken can't tell
the model what broke. A fact that is missing, or always there, is work for the tools
rather than for a model.

Each fault gets an engine and a poller of its own, with history, polling from before
the break as a game round does (every 30 seconds unless --poll-interval says
otherwise), so the table tools' changes and list_devices' events can tell what the
break did. The answers before the break and at each look after it go to lab/.evidence/,
each with how long it took, to read beside the report. A lossy cable is made beneath
the routers' network OS, as in the game (see gremlin.in_container). Run it from the
repository root with the lab deployed:

    python lab/evidence.py --lab enterprise                     # every fault with evidence, one at a time
    python lab/evidence.py --lab enterprise --faults prefix vlan
"""

from __future__ import annotations

import argparse
import asyncio
import itertools
import json
import logging
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from mcp import Client

import gremlin
from game import COUNTED
from gremlin import Evidence, Fault, GremlinError, Lab
from netgpt.chat import DEFAULT_CONTEXT, answer_limit, result_text
from netgpt.engine import Engine
from netgpt.inventory import Inventory
from netgpt.server import build_server
from netgpt.statistics import DEFAULT_INTERVAL, Poller

ANSWERS = Path("lab/.evidence")
# How long to keep looking for a fact the first look after a break didn't find, a poll at a time: a change shows once
# a poll has read the table since the break, an adjacency's event once the far end's dead timer has run out, and a
# cable's loss once two polls in a row have measured it. A slow device holds every poll back: the enterprise lab's
# Junos cores take about a minute to answer for their tables.
PATIENCE = 180.0
# How much of a record the report quotes.
QUOTED = 400

Call = tuple[str, str]


def call_of(evidence: Evidence) -> Call:
    """A tool call, as a key: the tool and its arguments in JSON."""
    return evidence.tool, json.dumps(evidence.arguments, sort_keys=True)


def compact(item: Any) -> str:
    """A record as the model reads it: a string as it is, anything else as compact JSON, as the chat sends it."""
    return item if isinstance(item, str) else json.dumps(item, separators=(",", ":"), ensure_ascii=False)


def records(text: str, part: str | None) -> list[str]:
    """
    The records of an answer that a fact's patterns are matched against, one at a time:
    the rows, changes, or events of a table's answer (part names which), each line of a
    command's output, or each line of an answer that isn't JSON (a refusal, say).
    """
    try:
        answer = json.loads(text)
    except ValueError:
        return text.splitlines()
    if isinstance(answer, dict) and isinstance(answer.get("output"), str):
        return answer["output"].splitlines()
    if isinstance(answer, dict):
        lists = [answer.get(part)] if part else list(answer.values())
        return [compact(item) for value in lists if isinstance(value, list) for item in value]
    return [compact(answer)]


def says(evidence: Evidence, text: str) -> str | None:
    """The first record of an answer that every one of the fact's patterns matches, or None."""
    for record in records(text, evidence.part):
        if all(re.search(pattern, record) for pattern in evidence.says):
            return record
    return None


@dataclass
class Finding:
    """What the tools said of one fact: the record that said it after the break, and before it, if any."""

    evidence: Evidence
    after: str | None = None
    before: str | None = None
    # Seconds after the break that the look which first found it began.
    seconds: float | None = None

    @property
    def verdict(self) -> str:
        if self.after is None:
            return "missing"
        return "always there" if self.before is not None else "found"


async def ask(client: Client, calls: list[Call], directory: Path) -> dict[Call, str]:
    """
    Make each call, and return the text the model would read of its answer. Each
    answer is kept in a file of its own in the directory, with how long it took.
    """
    directory.mkdir(parents=True, exist_ok=True)
    found = {}
    for number, (tool, arguments) in enumerate(calls, 1):
        started = time.monotonic()
        text = result_text(await client.call_tool(tool, json.loads(arguments)))
        took = time.monotonic() - started
        (directory / f"{number:02d}-{tool}.txt").write_text(f"{tool}({arguments}), in {took:.1f} s\n\n{text}\n")
        found[(tool, arguments)] = text
    return found


async def examine(inventory: Inventory, lab: Lab, fault: Fault, interval: float, limit: int, kept: Path) -> list[Finding]:
    """Break one fault, ask the tools before and after, and put the lab back."""
    calls = list(dict.fromkeys(call_of(evidence) for evidence in fault.evidence))
    findings = [Finding(evidence) for evidence in fault.evidence]
    wrong = await asyncio.to_thread(gremlin.settle, inventory, lab)
    if wrong:
        raise GremlinError(f"The lab isn't whole, so a fault's evidence would be muddled: {', '.join(wrong)}.")
    poller = Poller(inventory, interval=interval, history=True)
    async with Client(build_server(Engine(inventory, statistics=poller), max_answer=limit)) as client:
        # Two polls, so the history and the counters have the lab whole before the break.
        await asyncio.sleep(2 * interval + 5)
        before = await ask(client, calls, kept / "before")
        for finding in findings:
            finding.before = says(finding.evidence, before[call_of(finding.evidence)])
        # inflict waits for the fault to show (takes) after it commits it.
        await asyncio.to_thread(gremlin.inflict, inventory, lab, [fault])
        broke = time.monotonic() - fault.takes
        try:
            # A poll reads the tables after the break before the first look, and a cable has its counters counted.
            await asyncio.sleep(interval + (COUNTED if fault.polled else 0.0))
            deadline = time.monotonic() + PATIENCE
            for look in itertools.count(1):
                asked = time.monotonic() - broke
                after = await ask(client, calls, kept / f"after-{look}")
                for finding in findings:
                    if finding.after is None:
                        finding.after = says(finding.evidence, after[call_of(finding.evidence)])
                        if finding.after is not None:
                            finding.seconds = asked
                if all(finding.after is not None for finding in findings) or time.monotonic() >= deadline:
                    break
                await asyncio.sleep(interval)
        finally:
            await asyncio.to_thread(gremlin.mend, inventory, lab, [fault])
    wrong = await asyncio.to_thread(gremlin.settle, inventory, lab)
    if wrong:
        raise GremlinError(f"The lab didn't come back after repairing {fault.key}: {', '.join(wrong)}.")
    return findings


def quoted(record: str) -> str:
    return record if len(record) <= QUOTED else record[:QUOTED] + "..."


def report(fault: Fault, findings: list[Finding]) -> None:
    """Print what the tools told of a fault's facts."""
    found = sum(finding.verdict == "found" for finding in findings)
    print(f"\n{gremlin.label(fault)}: {found} of {len(findings)} facts found, and new since the break.", flush=True)
    for finding in findings:
        evidence = finding.evidence
        when = f" in {finding.seconds:.0f} s" if finding.seconds is not None else ""
        print(f"  {finding.verdict}{when}: {evidence.fact} ({evidence.tool}{f', {evidence.part}' if evidence.part else ''})")
        if finding.after is not None:
            print(f"      after:  {quoted(finding.after)}")
        if finding.before is not None:
            print(f"      before: {quoted(finding.before)}")


async def run(args: argparse.Namespace) -> bool:
    lab = gremlin.LABS[args.lab]
    names = args.faults or [name for name, fault in lab.faults.items() if fault.evidence]
    strays = [name for name in names if name not in lab.faults]
    if strays:
        raise GremlinError(f"Not faults in the {lab.name} lab: {', '.join(strays)}. Its faults are {', '.join(lab.faults)}.")
    bare = [name for name in names if not lab.faults[name].evidence]
    if bare or not names:
        raise GremlinError(f"No evidence is written for {', '.join(bare) or f'the {lab.name} lab'}'s faults yet.")
    inventory = Inventory.load(args.inventory or lab.inventory)
    run_directory = ANSWERS / f"{lab.name}-{datetime.now():%Y%m%d-%H%M%S}"
    results = []
    for name in names:
        fault = lab.faults[name]
        print(f"Breaking {gremlin.label(fault)}: {fault.complaint}", flush=True)
        findings = await examine(
            # A variant's place names a port, which has a slash in it.
            inventory, lab, fault, args.poll_interval, answer_limit(args.context), run_directory / fault.key.replace("/", "-")
        )
        report(fault, findings)
        results.append({
            "fault": fault.key,
            "facts": [
                {"fact": finding.evidence.fact, "tool": finding.evidence.tool, "verdict": finding.verdict,
                 "seconds": None if finding.seconds is None else round(finding.seconds, 1),
                 "after": finding.after, "before": finding.before}
                for finding in findings
            ],
        })
        (run_directory / "report.json").write_text(json.dumps(results, indent=2) + "\n")
    print(f"\nThe answers are in {run_directory}/.")
    return all(fact["verdict"] == "found" for result in results for fact in result["facts"])


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Break each fault, and check with no model that NetGPT's tools tell the facts that decide it."
    )
    parser.add_argument("--lab", choices=list(gremlin.LABS), default="enterprise", help="The lab (default: %(default)s).")
    parser.add_argument("--faults", nargs="+", help="Only these faults (default: every one with evidence written).")
    parser.add_argument(
        "--poll-interval", type=float, default=DEFAULT_INTERVAL,
        help="Seconds between the poller's reads of counters and tables (default: %(default)s).",
    )
    parser.add_argument(
        "--context", type=int, default=DEFAULT_CONTEXT,
        help="The context of the model the answers are sized for, in tokens (default: %(default)s).",
    )
    parser.add_argument("--inventory", type=Path, help="The lab's inventory (default: the lab's own).")
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    try:
        if not asyncio.run(run(args)):
            sys.exit(1)
    except GremlinError as error:
        sys.exit(str(error))


if __name__ == "__main__":
    main()
