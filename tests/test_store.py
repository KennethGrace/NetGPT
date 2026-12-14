"""
Tests for the stores that keep the poller's samples. Each test of what every store
must do runs against every kind of store, so the TimescaleDB store answers exactly
as the one in memory. The TimescaleDB store is tested only when NETGPT_TEST_STORE
names a database the tests may write to (postgresql://netgpt@127.0.0.1:5432/netgpt_test
with dev/compose.yml); each test works in a schema of its own, dropped afterwards.
"""

from __future__ import annotations

import contextlib
import os
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable

import pytest

from netgpt.primitives import InterfaceCounters, OspfNeighbor, QueueCounters
from netgpt.store import MemoryStore, QueueRate, Store, StoreError, rate

TEST_STORE = os.environ.get("NETGPT_TEST_STORE")

MakeStore = Callable[[float], Awaitable[Store]]


@contextlib.asynccontextmanager
async def timescale_stores() -> AsyncIterator[MakeStore]:
    """Makes TimescaleDB stores in a schema of the test's own, given the window each keeps."""
    import psycopg
    from psycopg.conninfo import make_conninfo

    from netgpt.store import TimescaleStore

    assert TEST_STORE
    schema = f"test_{secrets.token_hex(4)}"
    async with await psycopg.AsyncConnection.connect(TEST_STORE, autocommit=True) as connection:
        # In public, so dropping the test's schema leaves it for the next test.
        await connection.execute("CREATE EXTENSION IF NOT EXISTS timescaledb SCHEMA public")
        await connection.execute(f"CREATE SCHEMA {schema}")
    url = make_conninfo(TEST_STORE, options=f"-c search_path={schema},public")
    opened: list[Store] = []

    async def make(window: float) -> Store:
        store = TimescaleStore(url, window)
        await store.open()
        opened.append(store)
        return store

    try:
        yield make
    finally:
        for store in opened:
            await store.close()
        await drop_schema(schema)


async def drop_schema(schema: str) -> None:
    """
    Drop a test's schema, with its tables, rollups, and TimescaleDB's jobs on them. A drop
    that meets TimescaleDB's scheduler or a job working on them fails, with a deadlock or
    "tuple concurrently deleted": CI's fresh database runs both, and 2 of its 34 drops met
    one. So the jobs are deleted first, and a drop that still meets one is tried again.
    """
    import asyncio

    import psycopg

    for attempt in range(10):
        try:
            async with await psycopg.AsyncConnection.connect(TEST_STORE, autocommit=True) as connection:
                await connection.execute(
                    "SELECT delete_job(job_id) FROM timescaledb_information.jobs WHERE hypertable_schema = %s", (schema,)
                )
                await connection.execute(f"DROP SCHEMA {schema} CASCADE")
            return
        except (psycopg.errors.DeadlockDetected, psycopg.errors.InternalError_):
            if attempt == 9:
                raise
            await asyncio.sleep(0.5)


async def memory_store(window: float) -> Store:
    return MemoryStore(window)


@pytest.fixture
async def timescale() -> AsyncIterator[MakeStore]:
    """Makes TimescaleDB stores, given the window each keeps; skipped without a test database."""
    if not TEST_STORE:
        pytest.skip("Set NETGPT_TEST_STORE to a TimescaleDB URL to test the TimescaleDB store.")
    async with timescale_stores() as make:
        yield make


@pytest.fixture(params=["memory", "timescale"])
async def make_store(request: pytest.FixtureRequest) -> AsyncIterator[MakeStore]:
    """Makes a store of one kind, given the window it keeps."""
    if request.param == "memory":
        yield memory_store
        return
    if not TEST_STORE:
        pytest.skip("Set NETGPT_TEST_STORE to a TimescaleDB URL to test the TimescaleDB store.")
    async with timescale_stores() as make:
        yield make


def counters(
    device: str, interface: str, in_octets: int, carrier_transitions: int | None = 0, in_errors: int = 0
) -> InterfaceCounters:
    return InterfaceCounters(
        device=device, interface=interface, oper_state="up", speed_bps=10**9, in_octets=in_octets, out_octets=0,
        in_packets=0, out_packets=0, in_errors=in_errors, out_errors=0, in_discards=0, out_discards=0,
        carrier_transitions=carrier_transitions,
    )


def queue(
    name: str, sent: int, dropped: int = 0, classes: list[str] | None = None, interface: str = "ethernet-1/1"
) -> QueueCounters:
    """One of leaf1's output queues, which sends 1,500-octet packets and drops 1,000-octet ones."""
    return QueueCounters(
        device="leaf1", interface=interface, queue=name, forwarding_classes=classes or [f"fc{name[-1]}"],
        transmitted_packets=sent, transmitted_octets=sent * 1500, dropped_packets=dropped, dropped_octets=dropped * 1000,
    )


def ospf(state: str, uptime: int = 100, device: str = "hq-core") -> list[OspfNeighbor]:
    """A router's one OSPF neighbor, in a state, up for some seconds."""
    return [OspfNeighbor(
        device=device, network_instance="default", area="0.0.0.0", interface="ethernet-1/1.0", router_id="10.0.0.2",
        state=state, uptime_seconds=uptime,
    )]


def told(rates: list[QueueRate]) -> list[tuple]:
    """Each queue interval or rollup as (queue, start, end, sent, dropped), its times from START."""
    return [(found.queue, found.start - START, found.end - START, found.transmitted_packets, found.dropped_packets)
            for found in rates]


# A megabit per second, for a minute, in octets.
MEGABIT_MINUTE = 7_500_000

# The tests' samples are stamped from the start of 2100, a whole number of every step, where TimescaleDB's own jobs
# never reach. Stamped from 1970, they were older than every window: a retention job that ran during a test dropped
# them, and a refresh would have moved where reading in real time starts past them.
START = 4_102_444_800


@pytest.mark.anyio
async def test_samples_start_with_the_last_one_before_the_moment_so_the_first_interval_counts(make_store: MakeStore) -> None:
    store = await make_store(3600)
    for at in (0, 30, 60, 90):
        await store.add(START + at, [counters("leaf1", "ethernet-1/1", at * 1000)])

    async def since(moment: float) -> list[float]:
        return [sample.at - START for sample in await store.samples("leaf1", "ethernet-1/1", since=START + moment)]

    assert await since(45) == [30, 60, 90]
    assert await since(60) == [60, 90]
    assert await since(-10) == [0, 30, 60, 90]
    found = await store.samples("leaf1", "ethernet-1/1", since=START + 60)
    assert [sample.counters.in_octets for sample in found] == [60_000, 90_000]


@pytest.mark.anyio
async def test_every_port_of_every_device_polled_is_kept_apart(make_store: MakeStore) -> None:
    store = await make_store(3600)
    await store.add(START, [counters("leaf1", "ethernet-1/1", 1), counters("leaf1", "ethernet-1/2", 2)])
    await store.add(START, [counters("leaf2", "ethernet-1/1", 3)])
    assert sorted(await store.ports()) == [("leaf1", "ethernet-1/1"), ("leaf1", "ethernet-1/2"), ("leaf2", "ethernet-1/1")]
    [sample] = await store.samples("leaf2", "ethernet-1/1", since=START)
    assert sample.counters.in_octets == 3
    assert await store.samples("leaf2", "ethernet-1/9", since=START) == []


@pytest.mark.anyio
async def test_counters_come_back_as_the_device_reported_them(make_store: MakeStore) -> None:
    store = await make_store(3600)
    # An unsigned 64-bit counter near its top, past what a signed one holds, and a port that doesn't count flaps.
    reading = counters("leaf1", "ethernet-1/1", 2**64 - 1, carrier_transitions=None)
    await store.add(START + 0.25, [reading])
    [sample] = await store.samples("leaf1", "ethernet-1/1", since=START)
    assert (sample.at, sample.counters) == (START + 0.25, reading)


@pytest.mark.anyio
async def test_how_long_a_device_took_to_answer_comes_back_with_its_counters(make_store: MakeStore) -> None:
    store = await make_store(3600)
    await store.add(START, [counters("leaf1", "ethernet-1/1", 1)])
    await store.add(START + 30, [counters("leaf1", "ethernet-1/1", 2)], took=4.5)
    assert [sample.took for sample in await store.samples("leaf1", "ethernet-1/1", since=START)] == [0.0, 4.5]


@pytest.mark.anyio
async def test_each_interval_between_two_polls_is_kept_as_its_rate(make_store: MakeStore) -> None:
    store = await make_store(3600)
    for at, octets in ((0, 0), (30, 3_750_000), (60, 7_500_000), (90, 7_500_000)):
        await store.add(START + at, [counters("leaf1", "ethernet-1/1", octets)])
    found = await store.rates("leaf1", "ethernet-1/1", since=START)
    assert [(found.start - START, found.end - START, found.in_bps, found.peak_in_bps) for found in found] == [
        (0, 30, 1e6, 1e6), (30, 60, 1e6, 1e6), (60, 90, 0, 0)
    ]
    assert (found[0].seconds, found[0].flaps, found[0].speed_bps) == (30, 0, 10**9)
    assert [found.end - START for found in await store.rates("leaf1", "ethernet-1/1", since=START + 60)] == [90]
    assert await store.rates("leaf1", "ethernet-1/9", since=START) == []


@pytest.mark.anyio
async def test_an_interval_with_a_reset_or_longer_than_the_longest_is_not_measured_but_its_samples_are_kept(
    make_store: MakeStore,
) -> None:
    store = await make_store(3600)
    await store.add(START, [counters("leaf1", "ethernet-1/1", 9_000_000)])
    await store.add(START + 30, [counters("leaf1", "ethernet-1/1", 1_000)])  # The device restarted.
    await store.add(START + 60, [counters("leaf1", "ethernet-1/1", 3_751_000)], longest=90)
    await store.add(START + 300, [counters("leaf1", "ethernet-1/1", 4_000_000)], longest=90)  # Four minutes unpolled.
    found = await store.rates("leaf1", "ethernet-1/1", since=START)
    assert [(found.start - START, found.end - START, found.in_bps) for found in found] == [(30, 60, 1e6)]
    assert len(await store.samples("leaf1", "ethernet-1/1", since=START - 1)) == 4


@pytest.mark.anyio
async def test_rollups_average_the_intervals_that_end_in_each_step_and_keep_the_busiest(make_store: MakeStore) -> None:
    store = await make_store(3600)
    # A poll a minute from 0 to 600 seconds: 1 Mbit/s, but 7 in the minute to 240, and an error in the minute to 420.
    octets = errors = 0
    for at in range(0, 660, 60):
        octets += 0 if at == 0 else 7 * MEGABIT_MINUTE if at == 240 else MEGABIT_MINUTE
        errors += at == 420
        await store.add(START + at, [counters("leaf1", "ethernet-1/1", octets, in_errors=errors)])

    def told(found: list) -> list[tuple]:
        return [
            (found.start - START, found.end - START, found.seconds, found.in_bps, found.peak_in_bps, found.in_errors)
            for found in found
        ]

    # The minutes to 60, 120, 180, and 240 end in the first 5 minutes, the next five in the second, and one in the third.
    assert told(await store.rates("leaf1", "ethernet-1/1", since=START, step=300)) == [
        (0, 240, 240, 2.5e6, 7e6, 0), (240, 540, 300, 1e6, 1e6, 1), (540, 600, 60, 1e6, 1e6, 0)
    ]
    # A step begins at or after the moment: the one under way at 1 second is left out.
    assert [found.end - START for found in await store.rates("leaf1", "ethernet-1/1", since=START + 1, step=300)] == [540, 600]
    [hour] = await store.rates("leaf1", "ethernet-1/1", since=START, step=3600)
    assert (hour.start - START, hour.end - START, hour.seconds, hour.peak_in_bps, hour.in_errors) == (0, 600, 600, 7e6, 1)
    assert (hour.in_bps, hour.flaps, hour.speed_bps) == (pytest.approx(1.6e6), 0, 10**9)
    ten = await store.rates("leaf1", "ethernet-1/1", since=START, step=600)
    assert [(found.end - START, found.seconds, found.in_bps) for found in ten] == [
        (540, 540, pytest.approx(15e6 / 9)), (600, 60, 1e6)
    ]
    with pytest.raises(ValueError, match="whole number of 300 seconds"):
        await store.rates("leaf1", "ethernet-1/1", since=START, step=90)


@pytest.mark.anyio
async def test_a_rollup_counts_flaps_only_if_every_interval_in_it_did(make_store: MakeStore) -> None:
    store = await make_store(3600)
    for at, transitions in ((0, 4), (60, 5), (120, None), (180, 6), (360, 8), (420, 9)):
        await store.add(START + at, [counters("leaf1", "ethernet-1/1", 0, carrier_transitions=transitions)])
    assert [found.flaps for found in await store.rates("leaf1", "ethernet-1/1", since=START)] == [1, None, None, 2, 1]
    assert [found.flaps for found in await store.rates("leaf1", "ethernet-1/1", since=START, step=300)] == [None, 3]


@pytest.mark.anyio
async def test_each_queue_interval_is_kept_with_what_it_sent_and_dropped(make_store: MakeStore) -> None:
    store = await make_store(3600)
    for at, sent, dropped in ((0, 100, 0), (30, 400, 5), (60, 900, 5)):
        await store.add_queues(START + at, [queue("unicast-0", sent, dropped), queue("unicast-6", at)])
    assert told(await store.queue_rates("leaf1", "ethernet-1/1", since=START)) == [
        ("unicast-0", 0, 30, 300, 5), ("unicast-6", 0, 30, 30, 0), ("unicast-0", 30, 60, 500, 0), ("unicast-6", 30, 60, 30, 0),
    ]
    [first, *_] = await store.queue_rates("leaf1", "ethernet-1/1", since=START)
    assert (first.seconds, first.transmitted_octets, first.dropped_octets) == (30, 450_000, 5_000)
    assert told(await store.queue_rates("leaf1", "ethernet-1/1", since=START + 30)) == [
        ("unicast-0", 30, 60, 500, 0), ("unicast-6", 30, 60, 30, 0)
    ]
    assert await store.queue_rates("leaf1", "ethernet-1/2", since=START) == []


@pytest.mark.anyio
async def test_a_queue_that_carries_nothing_is_not_kept_until_it_does_and_then_its_first_packets_count(
    make_store: MakeStore,
) -> None:
    store = await make_store(3600)
    for at, sent, dropped in ((0, 0, 0), (30, 0, 0), (60, 10, 2), (90, 10, 2)):
        await store.add_queues(START + at, [queue("unicast-3", sent, dropped), queue("multicast-0", 0)])
    # Measured from the reading before it, when it had carried nothing; the interval after, when it carried nothing
    # again, isn't kept.
    assert told(await store.queue_rates("leaf1", "ethernet-1/1", since=START)) == [("unicast-3", 30, 60, 10, 2)]
    assert await store.queues("leaf1", "ethernet-1/1") == {"unicast-3": ["fc3"]}


@pytest.mark.anyio
async def test_a_queue_interval_with_a_reset_or_longer_than_the_longest_is_not_measured(make_store: MakeStore) -> None:
    store = await make_store(3600)
    await store.add_queues(START, [queue("unicast-0", 900, 9)])
    await store.add_queues(START + 30, [queue("unicast-0", 100, 1)])  # The device restarted.
    await store.add_queues(START + 60, [queue("unicast-0", 400, 3)], longest=90)
    await store.add_queues(START + 300, [queue("unicast-0", 500, 4)], longest=90)  # Four minutes unpolled.
    assert told(await store.queue_rates("leaf1", "ethernet-1/1", since=START)) == [("unicast-0", 30, 60, 300, 2)]


@pytest.mark.anyio
async def test_queue_rollups_add_up_each_queues_intervals_by_the_step_they_ended_in(make_store: MakeStore) -> None:
    store = await make_store(3600)
    # A poll a minute from 0 to 600 seconds: unicast-0 sends 100 packets a minute and drops one in the minute to 240;
    # unicast-6 sends 10 a minute from 360 on.
    sent = dropped = control = 0
    for at in range(0, 660, 60):
        sent += 100 if at else 0
        dropped += at == 240
        control += 10 if at > 300 else 0
        await store.add_queues(START + at, [queue("unicast-0", sent, dropped), queue("unicast-6", control)])
    assert told(await store.queue_rates("leaf1", "ethernet-1/1", since=START, step=300)) == [
        ("unicast-0", 0, 240, 400, 1), ("unicast-0", 240, 540, 500, 0), ("unicast-6", 300, 540, 40, 0),
        ("unicast-0", 540, 600, 100, 0), ("unicast-6", 540, 600, 10, 0),
    ]
    hour = await store.queue_rates("leaf1", "ethernet-1/1", since=START, step=3600)
    assert told(hour) == [("unicast-0", 0, 600, 1000, 1), ("unicast-6", 300, 600, 50, 0)]
    # A queue's seconds are those of the intervals it carried something in.
    assert [(found.queue, found.seconds, found.transmitted_octets) for found in hour] == [
        ("unicast-0", 600, 1_500_000), ("unicast-6", 300, 75_000)
    ]
    assert told(await store.queue_rates("leaf1", "ethernet-1/1", since=START + 1, step=600)) == [
        ("unicast-0", 540, 600, 100, 0), ("unicast-6", 540, 600, 10, 0)
    ]
    with pytest.raises(ValueError, match="whole number of 300 seconds"):
        await store.queue_rates("leaf1", "ethernet-1/1", since=START, step=90)


@pytest.mark.anyio
async def test_each_queue_keeps_the_forwarding_classes_it_last_carried(make_store: MakeStore) -> None:
    store = await make_store(3600)
    await store.add_queues(START, [queue("unicast-2", 5, classes=["fc2"]), queue("unicast-6", 5, interface="ethernet-1/2")])
    await store.add_queues(START + 30, [queue("unicast-2", 9, classes=["fc2", "fc3"])])
    assert await store.queues("leaf1", "ethernet-1/1") == {"unicast-2": ["fc2", "fc3"]}
    assert await store.queues("leaf1", "ethernet-1/2") == {"unicast-6": ["fc6"]}
    assert await store.queues("leaf1", "ethernet-1/9") == {}


def test_a_counter_that_goes_backwards_was_reset_and_that_interval_is_not_measured() -> None:
    from netgpt.store import Sample

    before, reset = Sample(0, counters("leaf1", "ethernet-1/1", 9_000_000)), Sample(30, counters("leaf1", "ethernet-1/1", 1))
    assert rate(before, reset) is None and rate(reset, before) is None
    assert rate(before, Sample(400, counters("leaf1", "ethernet-1/1", 9_000_000)), longest=90) is None


@pytest.mark.anyio
async def test_samples_and_rates_older_than_the_window_are_forgotten_in_memory() -> None:
    store = MemoryStore(60)
    for at in (0, 30, 60, 90):
        await store.add(at, [counters("leaf1", "ethernet-1/1", at)])
    assert [sample.at for sample in await store.samples("leaf1", "ethernet-1/1", since=0)] == [30, 60, 90]
    assert [found.end for found in await store.rates("leaf1", "ethernet-1/1", since=-1)] == [30, 60, 90]
    assert store.reach == 60


@pytest.mark.anyio
async def test_queue_intervals_older_than_the_window_are_forgotten_in_memory() -> None:
    store = MemoryStore(60)
    for at in (0, 30, 60, 90, 120):
        await store.add_queues(at, [queue("unicast-0", at)])
    assert [found.end for found in await store.queue_rates("leaf1", "ethernet-1/1", since=-1)] == [60, 90, 120]


@pytest.mark.anyio
async def test_a_table_that_reads_the_same_is_one_snapshot_seen_again_and_a_change_begins_the_next(
    make_store: MakeStore,
) -> None:
    store = await make_store(3600)
    for offset, state, uptime in [(0, "full", 100), (30, "full", 130), (60, "init", 0), (90, "full", 5)]:
        await store.keep_tables(START + offset, "hq-core", {"ospf_neighbors": ospf(state, uptime)}, longest=90)
    found = await store.snapshots(START)
    assert [(kept.at - START, kept.seen - START, [row["state"] for row in kept.rows or []]) for kept in found] == [
        (0, 30, ["full"]),
        (60, 60, ["init"]),
        (90, 90, ["full"]),
    ]
    # The first and the last read alike, uptimes aside, so they name the same rows.
    assert found[0].digest == found[2].digest != found[1].digest


@pytest.mark.anyio
async def test_a_device_that_couldn_t_be_read_is_a_gap_in_its_tables_not_a_change(make_store: MakeStore) -> None:
    store = await make_store(3600)
    refused = "hq-core: connection refused"
    for offset, read in [(0, ospf("full")), (30, refused), (60, refused), (90, ospf("full"))]:
        await store.keep_tables(START + offset, "hq-core", {"ospf_neighbors": read}, longest=90)
    found = await store.snapshots(START)
    assert [(kept.at - START, kept.seen - START, kept.error) for kept in found] == [
        (0, 0, None),
        (30, 60, refused),
        (90, 90, None),
    ]
    assert found[0].digest == found[2].digest and (found[1].digest, found[1].rows) == (None, None)


@pytest.mark.anyio
async def test_a_table_read_again_after_a_long_gap_begins_a_new_snapshot_so_the_gap_shows(make_store: MakeStore) -> None:
    store = await make_store(3600)
    await store.keep_tables(START, "hq-core", {"ospf_neighbors": ospf("full")}, longest=90)
    await store.keep_tables(START + 600, "hq-core", {"ospf_neighbors": ospf("full", 700)}, longest=90)
    found = await store.snapshots(START)
    assert [(kept.at - START, kept.seen - START) for kept in found] == [(0, 0), (600, 600)]
    assert found[0].digest == found[1].digest


@pytest.mark.anyio
async def test_snapshots_begin_with_the_one_current_at_the_moment_and_narrow_to_the_devices_and_tables_named(
    make_store: MakeStore,
) -> None:
    store = await make_store(3600)
    for offset, state in [(0, "full"), (60, "init"), (120, "full")]:
        await store.keep_tables(START + offset, "hq-core", {"lldp_neighbors": [], "ospf_neighbors": ospf(state)}, longest=90)
        await store.keep_tables(START + offset, "ops-core", {"ospf_neighbors": ospf("full", device="ops-core")}, longest=90)
    found = await store.snapshots(START + 90, until=START + 100)
    assert [(kept.device, kept.table, kept.at - START, kept.seen - START) for kept in found] == [
        ("hq-core", "lldp_neighbors", 0, 120),
        ("hq-core", "ospf_neighbors", 60, 60),
        ("ops-core", "ospf_neighbors", 0, 120),
    ]
    found = await store.snapshots(START + 90, devices=["hq-core"], tables=["ospf_neighbors"])
    assert [(kept.at - START, [row["state"] for row in kept.rows or []]) for kept in found] == [(60, ["init"]), (120, ["full"])]


@pytest.mark.anyio
async def test_snapshots_that_stopped_being_current_before_the_window_are_forgotten_in_memory_but_not_the_latest() -> None:
    store = MemoryStore(3600)
    await store.keep_tables(START, "hq-core", {"ospf_neighbors": ospf("full"), "lldp_neighbors": []})
    await store.keep_tables(START + 30, "hq-core", {"ospf_neighbors": ospf("init")})
    await store.keep_tables(START + 4000, "hq-core", {"ospf_neighbors": ospf("full")})
    found = await store.snapshots(0)
    # LLDP was read once, long ago, and is still what is known of it.
    assert [(kept.table, kept.at - START) for kept in found] == [("lldp_neighbors", 0), ("ospf_neighbors", 4000)]


@pytest.mark.anyio
async def test_a_table_kept_in_timescaledb_is_seen_again_after_a_restart(timescale: MakeStore) -> None:
    before = await timescale(3600)
    await before.keep_tables(START, "hq-core", {"ospf_neighbors": ospf("full")}, longest=90)
    await before.close()
    after = await timescale(3600)
    await after.keep_tables(START + 30, "hq-core", {"ospf_neighbors": ospf("full", 130)}, longest=90)
    assert [(kept.at - START, kept.seen - START) for kept in await after.snapshots(START)] == [(0, 30)]


@pytest.mark.anyio
async def test_timescaledb_keeps_a_table_flapping_between_two_states_as_two_sets_of_rows(timescale: MakeStore) -> None:
    import psycopg

    from netgpt.store import TimescaleStore

    store = await timescale(3600)
    assert isinstance(store, TimescaleStore)
    for offset in range(0, 300, 30):
        await store.keep_tables(START + offset, "hq-core", {"ospf_neighbors": ospf("full" if offset % 60 else "init")})
    async with await psycopg.AsyncConnection.connect(store.url) as connection:
        [(snapshots,)] = await (await connection.execute("SELECT count(*) FROM table_snapshots")).fetchall()
        [(rows,)] = await (await connection.execute("SELECT count(*) FROM table_rows")).fetchall()
    assert (snapshots, rows) == (10, 2)


@pytest.mark.anyio
async def test_timescaledb_forgets_snapshots_long_after_they_stopped_being_current_but_not_a_table_s_latest(
    timescale: MakeStore,
) -> None:
    import psycopg

    from netgpt.store import TimescaleStore

    # Stamped in 2000, so they stopped being current long before the store's window. table_snapshots isn't a
    # hypertable, so no TimescaleDB job drops them during the test: only the store, when it opens.
    old = 946_684_800
    store = await timescale(3600)
    await store.keep_tables(old, "hq-core", {"ospf_neighbors": ospf("full")}, longest=90)
    await store.keep_tables(old + 30, "hq-core", {"ospf_neighbors": ospf("init")}, longest=90)
    await store.keep_tables(old, "ops-core", {"ospf_neighbors": ospf("full", device="ops-core")}, longest=90)
    await store.close()
    again = await timescale(3600)
    assert isinstance(again, TimescaleStore)
    found = await again.snapshots(0)
    assert [(kept.device, kept.at - old, [row["state"] for row in kept.rows or []]) for kept in found] == [
        ("hq-core", 30, ["init"]),
        ("ops-core", 0, ["full"]),
    ]
    async with await psycopg.AsyncConnection.connect(again.url) as connection:
        [(rows,)] = await (await connection.execute("SELECT count(*) FROM table_rows")).fetchall()
    # hq-core's full neighbor went with its snapshot.
    assert rows == 2


@pytest.mark.anyio
async def test_timescaledb_drops_samples_older_than_the_window(timescale: MakeStore) -> None:
    import psycopg

    from netgpt.store import TimescaleStore

    store = await timescale(3600)
    assert isinstance(store, TimescaleStore)
    # The store's URL puts the test's schema first; ask TimescaleDB what it will drop from it, and when.
    async with await psycopg.AsyncConnection.connect(store.url) as connection:
        found = await connection.execute(
            "SELECT hypertable_name, config->>'drop_after' FROM timescaledb_information.jobs "
            "WHERE proc_name = 'policy_retention' AND hypertable_schema = current_schema()"
        )
        assert dict(await found.fetchall()) == {
            "interface_samples": "01:00:00", "interface_rates": "01:00:00", "interface_rates_5m": "90 days",
            "interface_rates_1h": "730 days", "queue_samples": "01:00:00", "queue_rates": "01:00:00",
            "queue_rates_5m": "90 days", "queue_rates_1h": "730 days",
        }
    assert store.reach == 730 * 24 * 3600


@pytest.mark.anyio
async def test_timescaledb_refreshes_each_rollup_no_further_back_than_its_source_keeps(timescale: MakeStore) -> None:
    import psycopg

    from netgpt.store import TimescaleStore

    store = await timescale(3600)
    assert isinstance(store, TimescaleStore)
    async with await psycopg.AsyncConnection.connect(store.url) as connection:
        found = await connection.execute(
            "SELECT hypertable_name, config->>'start_offset', config->>'end_offset' FROM timescaledb_information.jobs "
            "WHERE proc_name = 'policy_refresh_continuous_aggregate' AND hypertable_schema = current_schema()"
        )
        refreshes = {view: (start, end) for view, start, end in await found.fetchall()}
    # Half the hour the intervals are kept, and a third of the 90 days the 5-minute rollups are.
    assert refreshes == {
        "interface_rates_5m": ("00:30:00", "00:05:00"), "interface_rates_1h": ("30 days", "01:00:00"),
        "queue_rates_5m": ("00:30:00", "00:05:00"), "queue_rates_1h": ("30 days", "01:00:00"),
    }


@pytest.mark.anyio
async def test_samples_in_timescaledb_survive_a_restart(timescale: MakeStore) -> None:
    before = await timescale(3600)
    await before.add(START, [counters("leaf1", "ethernet-1/1", 1)])
    await before.add(START + 30, [counters("leaf1", "ethernet-1/1", 2)])
    await before.close()
    after = await timescale(3600)
    assert await after.ports() == [("leaf1", "ethernet-1/1")]
    assert [sample.counters.in_octets for sample in await after.samples("leaf1", "ethernet-1/1", since=START)] == [1, 2]
    # The first interval after the restart starts from the last sample before it.
    await after.add(START + 60, [counters("leaf1", "ethernet-1/1", 3_750_002)])
    found = await after.rates("leaf1", "ethernet-1/1", since=START + 30)
    assert [(found.start - START, found.end - START, found.in_bps) for found in found] == [(30, 60, 1e6)]


@pytest.mark.anyio
async def test_samples_kept_before_timescaledb_kept_how_long_each_took_read_as_taking_no_time(timescale: MakeStore) -> None:
    before = await timescale(3600)
    await before.add(START, [counters("leaf1", "ethernet-1/1", 1)], took=2.0)
    # The table as a store made it before it had the column.
    async with before._ready().connection() as connection:  # type: ignore[attr-defined]
        await connection.execute("ALTER TABLE interface_samples DROP COLUMN took")
    await before.close()
    after = await timescale(3600)
    await after.add(START + 30, [counters("leaf1", "ethernet-1/1", 2)], took=3.0)
    assert [sample.took for sample in await after.samples("leaf1", "ethernet-1/1", since=START)] == [0.0, 3.0]


@pytest.mark.anyio
async def test_queues_in_timescaledb_survive_a_restart(timescale: MakeStore) -> None:
    before = await timescale(3600)
    await before.add_queues(START, [queue("unicast-0", 100, 1)])
    await before.add_queues(START + 30, [queue("unicast-0", 200, 1)])
    await before.close()
    after = await timescale(3600)
    assert await after.queues("leaf1", "ethernet-1/1") == {"unicast-0": ["fc0"]}
    # The first interval after the restart starts from the queue's last sample before it.
    await after.add_queues(START + 60, [queue("unicast-0", 350, 4)])
    assert told(await after.queue_rates("leaf1", "ethernet-1/1", since=START + 30)) == [("unicast-0", 30, 60, 150, 3)]


@pytest.mark.anyio
async def test_a_timescaledb_store_keeps_working_after_the_database_drops_its_connections(timescale: MakeStore) -> None:
    import psycopg

    store = await timescale(3600)
    await store.add(START, [counters("leaf1", "ethernet-1/1", 1)])
    # As a database restart would: end every connection the store holds. The tests' database is theirs alone.
    async with await psycopg.AsyncConnection.connect(TEST_STORE, autocommit=True) as connection:
        await connection.execute(
            "SELECT pg_terminate_backend(pid, 5000) FROM pg_stat_activity "
            "WHERE datname = current_database() AND usename = current_user AND pid <> pg_backend_pid()"
        )
    await store.add(START + 30, [counters("leaf1", "ethernet-1/1", 2)])
    assert [sample.counters.in_octets for sample in await store.samples("leaf1", "ethernet-1/1", since=START)] == [1, 2]


@pytest.mark.anyio
async def test_two_timescaledb_stores_opening_at_once_set_up_one_database(timescale: MakeStore) -> None:
    import asyncio

    import psycopg

    from netgpt.store import TimescaleStore

    stores = await asyncio.gather(*(timescale(3600) for _ in range(4)))
    store = stores[0]
    assert isinstance(store, TimescaleStore)
    async with await psycopg.AsyncConnection.connect(store.url) as connection:
        found = await connection.execute(
            "SELECT hypertable_name, proc_name, count(*) FROM timescaledb_information.jobs "
            "WHERE hypertable_schema = current_schema() GROUP BY 1, 2"
        )
        jobs = await found.fetchall()
    # Each table's retention policy and each rollup's refresh, once, however many stores set them.
    assert len(jobs) == 12 and {count for *_, count in jobs} == {1}


def test_a_store_url_with_a_password_in_it_is_refused_without_saying_the_password() -> None:
    pytest.importorskip("psycopg")
    from netgpt.store import TimescaleStore

    with pytest.raises(StoreError, match="~/.pgpass") as refused:
        TimescaleStore("postgresql://netgpt:hunter2@127.0.0.1:5432/netgpt")
    assert "hunter2" not in str(refused.value)
