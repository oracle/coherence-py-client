# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Check ordered indexes through a primary transfer on both S2 services."""

import asyncio
import hashlib
import json
import time
from contextlib import AsyncExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable
from uuid import uuid4
from zipfile import ZipFile

from coherence import Extractors, Filters, NamedMap, Session
from coherence.comparator import SafeComparator
from coherence.filter import Filter
from coherence.pof import Int64
from tests.balanced_indexes import ownership, wait_for_balance
from tests.index_controls import verify_index
from tests.pof_types import NewAccount

CONTROL = (
    "com/tangosol/coherence/component/util/daemon/queueProcessor/service/grid/"
    "partitionedService/PartitionedCache$TransferControl.class"
)
# Only these observed class files can report the oracle/coherence#244 signature.
AFFECTED = {
    "9bbfb005b3b02ff642ba8ea0d17e3147d7f77d6c52f97fc14ee77bcaae85fbe6",  # 14.1.2-0-10
    "6e01e61cb6c1b9e6bc8ff02bfdbe79de47ccb2c2c2efe760b45cfeffa6717336",  # 15.1.1-0-6
    "0abe421cdffa11e5061d2627dd8858c97effe7b7768e17ce0467073a2c61139c",  # 26.1 and 26.10
    "e6b988b88fffb69ddcd326606f048ee605689c08b4c5ffe7b05e9ab63c261a18",  # 27.01 build 69
}
BALANCE = Extractors.extract("balance")
BASE = 2**32  # Force Long on the JSON observer as well as the original client.
ROWS = {f"k{i:02}": NewAccount("EUR", BASE + i % 4, "Ada") for i in range(32)}
EQUAL = sorted(k for k, v in ROWS.items() if v.balance == BASE + 1)
GREATER = sorted(k for k, v in ROWS.items() if v.balance > BASE + 1)
Members = tuple[Any, Any]


def predicate(wire: str, greater: bool = False) -> Filter:
    target = Int64(BASE + 1) if wire == "pof" else BASE + 1
    return (Filters.greater if greater else Filters.equals)(BALANCE, target)


@dataclass
class Case:
    service: str
    history: str
    cache: NamedMap[str, Any]
    observer: NamedMap[str, Any]

    @property
    def wire(self) -> str:
        return self.cache.session.format

    async def check(self, phase: str, residual: frozenset[str] = frozenset()) -> None:
        greater = phase == "range"
        keys = GREATER if greater else EQUAL
        if phase in ("updated", "removed"):
            keys = [*keys, "k00"]
        await verify_index(
            self.cache,
            self.observer,
            "balance",
            predicate("json", greater),
            None if phase == "removed" else True,
            keys,
            client_predicate=predicate(self.wire, greater),
            residual_keys=residual,
        )


async def prepare(client: Session, recorder: Session, service: str, history: str) -> Case:
    cache = await client.get_cache(f"{service}-{uuid4().hex}")
    observer = cache if client is recorder else await recorder.get_map(cache.name)
    case = Case(service, history, cache, observer)
    await cache.put_all(ROWS)
    if history in ("retained", "removed"):
        await cache.add_index(BALANCE, ordered=True, comparator=SafeComparator())
        await case.check("initial")
        if history == "removed":
            await cache.remove_index(BALANCE)
    elif history == "read":
        assert sorted([k async for k in await cache.keys(predicate(case.wire))]) == EQUAL
    # Even a single unindexed read would change the writes-only control.
    return case


async def during_join(members: Members, cases: list[Case]) -> list[Any]:
    stop = asyncio.Event()
    ready: list[asyncio.Event] = []
    intervals: dict[tuple[str, str], list[tuple[int, int]]] = {}

    async def read(case: Case, started: asyncio.Event) -> None:
        calls: list[tuple[int, int]] = []
        intervals[case.service, case.wire] = calls
        queries = [(predicate(case.wire), EQUAL), (predicate(case.wire, True), GREATER)]
        while not stop.is_set():
            for query, keys in queries:
                start = time.time_ns() // 1000
                actual = [k async for k in await case.cache.keys(query)]
                calls.append((start, time.time_ns() // 1000))
                assert sorted(actual) == keys, (case.cache.name, actual)
            started.set()

    first, second = members
    assert first.request("single", "SINGLE") == "true"
    async with asyncio.TaskGroup() as tasks:
        for case in cases:
            if case.history == "retained":
                ready.append(asyncio.Event())
                tasks.create_task(read(case, ready[-1]))
        await asyncio.gather(*(event.wait() for event in ready))
        second.request("join", "JOIN")
        settled = await asyncio.to_thread(wait_for_balance, members)
        stop.set()

    # Both JVMs and Python share a clock. Require a transfer during every series.
    # Count individual calls spanning a notification separately from the series.
    commits = json.loads(first.request("commits", "COMMITS"))
    for (service, wire), calls in intervals.items():
        times = commits[service]
        assert any(calls[0][0] < t < calls[-1][1] for t in times), (service, wire, times)
        overlaps = sum(any(start < t < end for t in times) for start, end in calls)
        print(f"transfer {wire} to {service}: {len(calls)} queries, {len(times)} commits, {overlaps} overlaps")
    return settled


def index_state(member: Any, name: str) -> str:
    # Wait only for publication of the owned indexes, never for a partial unscoped view to heal.
    deadline = time.monotonic() + 5
    while (state := member.request("index " + name, "INDEX")) == "building":
        if time.monotonic() >= deadline:
            raise TimeoutError(f"{member.role} did not publish {name}")
        time.sleep(0.01)
    return state


def residual_keys(members: Members, case: Case, strict: bool) -> frozenset[str]:
    first, second = members
    name = case.cache.name
    incoming = index_state(second, name)
    assert incoming == "complete", (name, incoming)
    state = index_state(first, name)
    old, new = [frozenset(m.request("local " + name, "LOCAL").split()) for m in members]
    assert old and new and old.isdisjoint(new) and old | new == ROWS.keys()
    if state == "complete":
        return frozenset()
    # Only the original owner's keys can contribute to the #244 residual scan.
    assert not strict and state == "partial" and case.history in ("read", "removed"), (case.history, state)
    return old


async def exercise(members: Members, clients: tuple[Session, Session], strict: bool) -> None:
    assert members[0].request("single", "SINGLE") == "true"
    cases = [
        await prepare(client, clients[0], service, history)
        for client in clients
        for service in ("pof", "java")
        for history in ("retained", "removed", "read", "writes")
    ]
    settled = await during_join(members, cases)
    for case in cases:
        try:
            if case.history != "retained":
                await case.cache.add_index(BALANCE, ordered=True, comparator=SafeComparator())
            residual = residual_keys(members, case, strict)
            await case.check("equal", residual)
            await case.check("range", residual)
            await case.cache.put("k00", NewAccount("EUR", BASE + 1, "Ada"))
            await case.check("updated", residual)
            await case.cache.remove_index(BALANCE)
            await case.check("removed")
            print(f"transfer {case.wire} to {case.service} {case.history}: {len(residual)} residual keys")
        except Exception as error:
            error.add_note(f"{case.wire} to {case.service}, {case.history}, {case.cache.name}")
            raise
    assert ownership(members) == settled, "Partition ownership changed after settling"


async def transfer(
    members: Members,
    port: str,
    protocol: int,
    strict: bool,
    connect: Callable[[str, int, str], Awaitable[Session]],
) -> None:
    async with AsyncExitStack() as stack, asyncio.timeout(90):
        recorder = await connect(port, protocol, "json")
        stack.push_async_callback(recorder.close)
        native = await connect(port, protocol, "pof")
        stack.push_async_callback(native.close)
        await exercise(members, (recorder, native), strict)


def run_transfers(
    s2: Any,
    cp: str,
    core: Path,
    runner: asyncio.Runner,
    connect: Callable[[str, int, str], Awaitable[Session]],
    strict: bool,
) -> None:
    with ZipFile(core) as jar:
        digest = hashlib.sha256(jar.read(CONTROL)).hexdigest()
    strict = strict or digest not in AFFECTED
    main = "grpc.client.interop.IndexMember"
    for protocol in (0, 1):
        cluster = "py-transfer-" + uuid4().hex
        ports = s2.ports()
        with (
            s2.member(cp, "proxy", cluster, *ports, main) as first,
            s2.member(cp, "storage", cluster, *ports, main + "$Joining") as second,
        ):
            runner.run(transfer((first, second), str(ports[1]), protocol, strict, connect))
            for member in (first, second):
                actual, origin = member.request("core", "CORE").split(" ", 1)
                assert actual == digest and core.samefile(origin), (actual, origin)
            print(f"verified index transfer on v{protocol} strict={strict} TransferControl={digest}", flush=True)
