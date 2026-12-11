"""
The roles module says who is asking NetGPT's engine and what they may do. A
person or program that logs in through the engine's issuer has the roles the
issuer gives them (Keycloak's realm roles, in realm_access): VIEWER reads the
network (the tables, the graphs, paths, traffic, and charts), and OPERATOR runs
commands on its devices as well (show, ping, and ping_sweep). The commands are
read-only too, but each one logs in to a device and runs there, and pings send
traffic. The engine's own token, and the page's, may do both.

The faces that know who is asking (the API, the MCP tools over HTTP, and the
page) hold the caller in ASKING while they answer, and the engine checks it
before each command and logs who ran it (COMMANDS_LOG). A face that knows no one
(netgpt-mcp over stdio, a chat's own engine in the terminal) may do anything the
inventory allows.
"""

from __future__ import annotations

import contextlib
import logging
import sys
from collections.abc import Iterator, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

VIEWER = "netgpt-viewer"
OPERATOR = "netgpt-operator"
# The tools that run commands, which a caller without the operator role isn't offered.
COMMANDS = frozenset({"show", "ping", "ping_sweep"})
# What the engine's own token, and the page's, may do: everything.
EVERY_ROLE = frozenset({VIEWER, OPERATOR})
# Where the engine says who ran each command, and who was refused one.
COMMANDS_LOG = "netgpt.commands"


@dataclass(frozen=True)
class Caller:
    """
    Who a request came from: a person's username, or a program's client ID (or the engine's own token), and the
    roles they have.
    """

    name: str
    person: bool
    roles: frozenset[str] = field(default=frozenset())

    @property
    def may_read(self) -> bool:
        return bool(self.roles & EVERY_ROLE)

    @property
    def may_run(self) -> bool:
        return OPERATOR in self.roles

    @property
    def withheld(self) -> str:
        """What a model working for them is told about the commands it isn't offered."""
        return (
            f"show, ping, and ping_sweep aren't offered: {self.name} may read the network, but running commands on "
            f"its devices needs the {OPERATOR} role. Answer from the typed tools, and say when a command would settle it."
        )

    @property
    def missing(self) -> str:
        """What the issuer needs to give them to read, said plainly."""
        return f"{self.name} has no NetGPT role: give them {VIEWER} to read the network, or {OPERATOR} to run commands too."


def roles_in(claims: Mapping[str, Any]) -> frozenset[str]:
    """The roles a token gives: Keycloak's realm roles (realm_access), or a plain roles claim, as other issuers write it."""
    realm = claims.get("realm_access")
    found = realm.get("roles") if isinstance(realm, Mapping) else claims.get("roles")
    return frozenset(str(role) for role in found) if isinstance(found, list) else frozenset()


# Who the request being answered came from, while a face that knows answers it.
ASKING: ContextVar[Caller | None] = ContextVar("asking", default=None)
# Where an HTTP request's ASGI scope carries its caller, from the gate that admitted it to the MCP tools behind it.
CALLER_SCOPE = "netgpt.caller"


@contextlib.contextmanager
def asking(caller: Caller | None) -> Iterator[None]:
    """Hold caller as the one asking until the block ends."""
    held = ASKING.set(caller)
    try:
        yield
    finally:
        ASKING.reset(held)


def log_commands() -> None:
    """Write who ran each command, and who was refused one, to stderr, whatever the rest of the logging is set to."""
    log = logging.getLogger(COMMANDS_LOG)
    if not log.handlers:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(logging.Formatter("%(asctime)s %(message)s", "%Y-%m-%d %H:%M:%S"))
        log.addHandler(handler)
    log.setLevel(logging.INFO)
    log.propagate = False
