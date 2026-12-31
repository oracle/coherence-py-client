# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Verify query scope and portable routing independently against Java storage observations."""

import asyncio
from collections import Counter
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

from coherence import Extractors, Filters, Session, pof
from coherence.event import MapEvent, MapListener
from coherence.filter import Filter


@dataclass(frozen=True)
class Child:
    parent: str | None
    id: int


@dataclass(frozen=True)
class Routed:
    partition: int
    id: int


def register_routes(context: pof.PofContext) -> None:
    def child(writer: pof.PofWriter, key: Child) -> None:
        writer.write_string(0, key.parent)
        writer.write_int64(1, key.id)

    def routed(writer: pof.PofWriter, key: Routed) -> None:
        writer.write_int32(0, key.partition)
        writer.write_int64(1, key.id)

    context.register(10007, Child, version=0, read=lambda r: Child(r.read_string(0), r.read_int64(1)), write=child)
    context.register(10008, Routed, version=0, read=lambda r: Routed(r.read_int32(0), r.read_int64(1)), write=routed)


ID = 2**53 + 1


async def _check_scope(cache: Any, predicate: Filter, expect: dict[Any, Any]) -> None:
    keys = [k async for k in await cache.keys(predicate)]
    assert len(keys) == len(expect) and set(keys) == set(expect), (expect, keys)
    values = [v async for v in await cache.values(predicate)]
    assert Counter(values) == Counter(expect.values()), (expect, values)
    entries = [(e.key, e.value) async for e in await cache.entries(predicate)]
    assert len(entries) == len(expect) and dict(entries) == expect, (expect, entries)


async def partition_queries(session: Session, storage: Any, service: str) -> None:
    """Java's storage member chooses the keys using the service partitioning strategy."""
    number = pof.Int32 if session.format == "pof" else int
    name = f"{service}-{uuid4().hex}"
    cache = await session.get_cache(name)
    count = 257  # Configured on both S2 services.
    try:
        first, a, b, c, _ = storage.request(f"route {name} string plan", "PLAN").split()
        second, d, _, _, _ = storage.request(f"route {name} integer plan", "PLAN").split()
        left, right = int(first), int(second)
        assert left != right and len({a, b, c, d}) == 4
        matching = {a: number(11), b: number(11)}
        outside = {d: number(13)}
        all_rows = {**matching, c: number(3), **outside}
        await cache.put_all(all_rows)
        above = Filters.greater(Extractors.identity(), number(10))
        await _check_scope(cache, above.in_partitions(count, [left]), matching)
        await _check_scope(cache, Filters.in_partitions(above, count, [right, left]), {**matching, **outside})
        await _check_scope(cache, Filters.always().in_partitions(count, []), {})
        await _check_scope(cache, Filters.always().in_partitions(count, set(range(count)) - {left}), outside)
        await _check_scope(cache, Filters.always().in_partitions(count, range(count)), all_rows)
    finally:
        await cache.release()
    print(f"verified partition queries on v{session._protocol_version} {session.format} to {service}")


async def associated_queries(session: Session, storage: Any, service: str) -> None:
    native = session.format == "pof"
    number = pof.Int32 if native else int
    anchors: dict[str, Any] = {"string": "anchor", "integer": number(1)}
    if native:
        anchors["long"] = pof.Int64(1)
        if service == "pof":
            anchors.update(child=Child("anchor", ID), routed=Routed(17, ID))

    for kind, key in anchors.items():
        name = f"{service}-{uuid4().hex}"
        cache = await session.get_cache(name)
        try:
            part, a, b, c, outside = storage.request(f"route {name} {kind} plan", "PLAN").split()
            assert int(part) >= 0 and len({a, b, c, outside}) == 4
            await cache.put_all({a: number(11), b: number(11), c: number(3), outside: number(13)})
            assert not await cache.contains_key(key)
            predicate = Filters.greater(Extractors.identity(), number(10)).associated_with(key)
            for present in (False, True):
                expect: dict[Any, Any] = {a: number(11), b: number(11)}
                if present:
                    await cache.put(key, number(14))
                    expect[key] = number(14)
                await _check_scope(cache, predicate, expect)
        finally:
            await cache.release()
    print(f"verified {len(anchors)} associated queries on v{session._protocol_version} {session.format} to {service}")


async def routed_keys(session: Session, storage: Any) -> None:
    name = f"pof-{uuid4().hex}"
    cache = await session.get_cache(name)
    keys: dict[str, Any] = {"child": Child("anchor", ID), "routed": Routed(17, ID)}
    events: asyncio.Queue[MapEvent[Any, Any]] = asyncio.Queue()
    listener = MapListener().on_any(events.put_nowait)
    frame = session._serializer.serialize_key

    parent_part = storage.request(f"route {name} string plan", "PLAN").split()[0]

    def check(kind: str, op: str, expected: int | None) -> None:
        encoded, part, natural, value, in_part, in_other = storage.request(f"route {name} {kind} {op}", "ROUTE").split()
        assert part != natural and in_other == "false"
        assert in_part == ("true" if expected is not None else "false")
        assert value == ("null" if expected is None else str(expected))
        assert encoded == frame(keys[kind]).hex()
        if kind == "routed":
            assert part == "17"
        else:
            assert part == parent_part

    async def expect(key: Any, description: str) -> None:
        event = await asyncio.wait_for(events.get(), 5)
        assert (event.key, event._key_bytes, event.description) == (key, frame(key), description)

    try:
        for kind, key in keys.items():
            await cache.add_map_listener(listener, key)
            check(kind, "put", 31)
            await expect(key, "insert")
            assert await cache.get(key) == pof.Int32(31)
        assert {e.key: e.value async for e in await cache.get_all(set(keys.values()))} == dict.fromkeys(
            keys.values(), pof.Int32(31)
        )
        await cache.put_all(dict.fromkeys(keys.values(), pof.Int32(32)))
        received = [await asyncio.wait_for(events.get(), 5) for _ in keys]
        assert {(e.key, e._key_bytes, e.description) for e in received} == {
            (k, frame(k), "update") for k in keys.values()
        }
        for kind, key in keys.items():
            check(kind, "check", 32)
            assert await cache.remove(key) == pof.Int32(32)
            await expect(key, "delete")
            check(kind, "check", None)
            assert await cache.put(key, pof.Int32(33)) is None
            await expect(key, "insert")
            check(kind, "check", 33)
            check(kind, "remove", None)
            await expect(key, "delete")
            assert not await cache.contains_key(key)
            await cache.remove_map_listener(listener, key)
        assert events.empty() and await cache.size() == 0
    finally:
        await cache.release()
    print(f"verified associated and partition-aware POF keys on v{session._protocol_version}")
