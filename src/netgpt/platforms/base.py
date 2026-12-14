"""
The base platform module defines the interface every network platform implements.

A platform turns NetGPT's questions (LLDP neighbors, ARP, routes, ...) into calls
to one kind of device and returns typed primitives. Queries a platform does not
implement raise UnsupportedError, which a multi-device query reports per device
instead of failing the whole request.
"""

from __future__ import annotations

import asyncio
import re
from abc import ABC, abstractmethod
from types import TracebackType
from typing import ClassVar

from netgpt.guard import CliPolicy
from netgpt.inventory import Credentials, Device, InventoryError
from netgpt.primitives import (
    ArpEntry,
    BgpSession,
    CommandOutput,
    Interface,
    InterfaceCounters,
    LldpNeighbor,
    MacEntry,
    OspfInterface,
    OspfNeighbor,
    PingResult,
    QueueCounters,
    Route,
    SystemInfo,
)


class PlatformError(RuntimeError):
    """A device could not answer a query: an API error, a refused login, or an unexpected reply."""


class UnsupportedError(PlatformError):
    """The platform does not implement the requested query."""


def lldp_off(device: str, why: str) -> PlatformError:
    """
    The error for a device that isn't running LLDP, which the topology reports beside
    the graph: such a device neither sends LLDP nor hears it, so no cable to it shows.
    """
    return PlatformError(
        f"{device}: LLDP isn't running ({why}), so it neither sends LLDP nor hears it, and no cable to it can be found from LLDP."
    )


def aggregated(device: str, interfaces: list[Interface], members: list[tuple[str, str, str | None]]) -> list[Interface]:
    """
    A record for each port in an aggregate, given its name, its aggregate's, and its
    state: in no network instance of its own, since what it carries is the
    aggregate's, and bridged where one of the aggregate's subinterfaces bridges.
    """
    bridging = {interface.name.split(".")[0] for interface in interfaces if interface.mode == "bridged"}
    return [
        Interface(
            device=device,
            name=name,
            mode="bridged" if aggregate in bridging else "routed",
            oper_state=state,
            aggregate=aggregate,
        )
        for name, aggregate, state in members
    ]


class Platform(ABC):
    """
    One connection to one device. Use it as an async context manager so the
    underlying connection is always closed.
    """

    policy: ClassVar[CliPolicy]
    # Ports on the out-of-band management network, which the topology keeps apart from the data plane.
    management_interfaces: ClassVar[re.Pattern[str] | None] = None
    # How many pings a sweep may have in flight at once over one connection to the device.
    sweep_width: ClassVar[int] = 1
    # The port counter (out_errors or out_discards) the platform also counts its output queues' drops in, if any, so
    # traffic counts each drop once: as the queue's.
    queue_drops_counted_in: ClassVar[str | None] = None
    # Whether in_packets counts the packets that arrived with errors too. If not, they are added back to tell what
    # arrived over a cable from what never did.
    in_packets_count_errors: ClassVar[bool] = False
    # What the platform counts among its input errors besides damaged packets, if anything is known to be: an error run
    # there isn't only a cable or optic, and the events say so.
    in_errors_include: ClassVar[str | None] = None

    def __init__(self, device: Device, credentials: Credentials) -> None:
        if device.tls_ca is not None and not device.tls_ca.is_file():
            raise InventoryError(f"TLS CA file {device.tls_ca} for {device.name} does not exist. Is the lab deployed?")
        self.device = device
        self.credentials = credentials

    async def __aenter__(self) -> Platform:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.close()

    async def open(self) -> None:
        """
        Log in to the device, if its platform logs in before a request, so the next
        request goes straight to it. Raises PlatformError if the login fails, as that
        request would have. The poller logs in to every device before reading any
        device's counters, so they are read together.
        """

    async def close(self) -> None:
        """Release the connection to the device."""

    async def show(self, command: str, max_chars: int = 50_000) -> CommandOutput:
        """Run a read-only CLI command after checking it against the platform's policy."""
        checked = self.policy.check(command)
        output = await self._run_checked_cli(checked)
        truncated = len(output) > max_chars
        if truncated:
            output = output[:max_chars] + f"\n... [truncated at {max_chars} characters]"
        return CommandOutput(device=self.device.name, command=checked, output=output, truncated=truncated)

    @abstractmethod
    async def _run_checked_cli(self, command: str) -> str:
        """Run a command that has already passed the policy check and return its text output."""

    def _unsupported(self, query: str) -> UnsupportedError:
        return UnsupportedError(f"{self.device.platform} does not support {query} yet.")

    async def system(self) -> list[SystemInfo]:
        """
        Return what the device says about itself: its hostname, hardware model, software
        version, serial number, and when it last started. One row, as a list like every
        table's, so the poller and the history take it as they take the others.
        """
        raise self._unsupported("system information")

    async def lldp_neighbors(self) -> list[LldpNeighbor]:
        """Return the device's LLDP adjacencies."""
        raise self._unsupported("LLDP neighbors")

    async def interfaces(self) -> list[Interface]:
        """Return the device's logical interfaces: network instance, routed or bridged, and addresses."""
        raise self._unsupported("interfaces")

    async def interface_counters(self) -> list[InterfaceCounters]:
        """Return each port's traffic and error counters, and its speed."""
        raise self._unsupported("interface counters")

    async def queue_counters(self) -> list[QueueCounters]:
        """Return every output queue's counters on every port, the queues that have carried nothing included."""
        raise self._unsupported("queue counters")

    async def counters(self) -> tuple[list[InterfaceCounters], list[QueueCounters]]:
        """
        One poll's counters: every port's, and its output queues'. A platform that can
        reads both at once, so a drop counted in both is in both readings or neither. A
        platform that doesn't read queues has none.
        """
        ports = await self.interface_counters()
        try:
            queues = await self.queue_counters()
        except UnsupportedError:
            queues = []
        return ports, queues

    async def mac_table(self) -> list[MacEntry]:
        """Return the device's layer 2 forwarding entries across all network instances."""
        raise self._unsupported("MAC tables")

    async def arp_table(self) -> list[ArpEntry]:
        """Return the device's ARP bindings."""
        raise self._unsupported("ARP tables")

    async def routes(self, network_instance: str) -> list[Route]:
        """Return the routing table of one network instance (VRF): IPv4, and IPv6 where the platform reads it."""
        raise self._unsupported("routing tables")

    async def bgp_sessions(self) -> list[BgpSession]:
        """Return the device's BGP sessions, in every network instance."""
        raise self._unsupported("BGP sessions")

    async def ospf_interfaces(self) -> list[OspfInterface]:
        """Return the interfaces the device runs OSPF on, in every network instance."""
        raise self._unsupported("OSPF")

    async def ospf_neighbors(self) -> list[OspfNeighbor]:
        """Return the device's OSPF neighbors, in every network instance."""
        raise self._unsupported("OSPF")

    async def ping(self, destination: str, count: int, network_instance: str) -> PingResult:
        """Send ICMP echo requests from the device to a destination."""
        raise self._unsupported("ping")

    async def ping_sweep(self, destinations: list[str], count: int, network_instance: str) -> list[PingResult]:
        """
        Ping every destination from the device, sweep_width at a time, and return all
        the results. A ping that fails, rather than going unanswered, is tried once more;
        if it fails again, so does the sweep, since an address it couldn't try isn't
        known to be empty.
        """
        gate = asyncio.Semaphore(self.sweep_width)

        async def one(destination: str) -> PingResult:
            async with gate:
                try:
                    return await self.ping(destination, count, network_instance)
                except UnsupportedError:
                    raise
                except PlatformError:
                    return await self.ping(destination, count, network_instance)

        results = await asyncio.gather(*(one(destination) for destination in destinations), return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                raise result
        return results
