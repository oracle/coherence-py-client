# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Cross-check dirty-key repairs against independent backing queries in the shared JVM fixture."""

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any
from unittest.mock import patch
from uuid import uuid4

from coherence import Extractors, Filters, Options, Session, pof
from coherence._repair import RepairQuery
from coherence.filter import Filter, InKeySetFilter
from tests.pof_types import Key, register_key
from tests.unit.pof_manifest import load_manifest


async def repair_queries(session: Session, writer: Session, service: str) -> None:
    name = f"{service}-{uuid4().hex}"
    cache = await session.get_cache(name)
    producer = await writer.get_cache(name)
    frame = session._serializer.serialize_key
    number = pof.Int32 if session.format == "pof" else int
    predicate = Filters.greater(Extractors.identity(), number(10))
    query = RepairQuery(cache, predicate)
    view = load_manifest()["view"]
    assert (query.remove_filter.mask, query.upsert_filter.mask) == (view["masks"]["remove"], view["masks"]["upsert"])

    # A full scan must also include the independent, unchanged match.
    await producer.put("outside", number(88))
    dirty = ["changed", "left", "deleted", "expired", "absent", "entered"]
    await producer.put_all({k: number(15) for k in ("changed", "left", "deleted", "expired")})
    await producer.put("entered", number(5))
    before = await query.read()
    await producer.put("left", number(8))
    await producer.put("entered", number(12))
    await producer.put("changed", number(27))
    await producer.remove("deleted")
    await producer.put("expired", number(19), ttl=100)
    async with asyncio.timeout(5):
        while await producer.contains_key("expired"):
            await asyncio.sleep(0.02)

    repaired = await query.read(dirty)
    assert {e.key: e.value for e in repaired.values()} == {"changed": number(27), "entered": number(12)}
    for key in dirty:
        before.pop(frame(key), None)
    before.update(repaired)
    reference = {frame(e.key): e.value async for e in await cache.entries(filter=predicate)}
    assert {k: e.value for k, e in before.items()} == reference

    # Never infer membership from a value's truthiness or Python key equality.
    all_entries = RepairQuery(cache, Filters.always())
    keys: list[Any] = ["🥁", True, number(1)]
    if session.format == "pof":
        keys.append(pof.Int64(1))
    values = [None, False, number(0), number(7)]
    for key, value in zip(keys, values):
        await producer.put(key, value)
    matches = await all_entries.read(keys + ["absent"])
    assert len(matches) == len(keys)
    for key, value in zip(keys, values):
        row = matches[frame(key)]
        assert type(row.key) is type(key) and row.key == key
        assert type(row.value) is type(value) and row.value == value

    if session.format == "json":
        # A JSON Long in a key set need not keep its width. Retain the filtered rescan.
        await producer.put(2**32, number(44))
        subset = await all_entries.read([2**32, "absent"])
        assert list(subset) == [frame(2**32)] and subset[frame(2**32)].value == number(44)
    print(f"verified repair, expiry and presence on v{session._protocol_version} {session.format} to {service}")


@dataclass(frozen=True)
class _AccountKey:
    """The S2 Account schema with an immutable, hashable Python binding."""

    owner: str | None
    balance: int
    currency: str | None

    @staticmethod
    def write(writer: pof.PofWriter, key: "_AccountKey") -> None:
        writer.write_string(0, key.owner)
        writer.write_int64(1, key.balance)
        writer.write_string(2, key.currency)


async def pof_repair_keys(port: str, version: int) -> None:
    context = pof.PofContext().register(
        10002,
        _AccountKey,
        version=2,
        read=lambda r: _AccountKey(r.read_string(0), r.read_int64(1), r.read_string(2)),
        write=_AccountKey.write,
    )
    register_key(context)
    options = Options(address=f"127.0.0.1:{port}", ser_format="pof", pof_context=context)
    session = await Session.create(options) if version else Session(options)
    try:
        assert session._protocol_version == version
        for service in ("pof", "java"):
            await _restricted_rows(session, service)
    finally:
        await session.close()


async def _restricted_rows(session: Session, service: str) -> None:
    keys: list[Any] = [
        True,
        "1",
        pof.Int16(1),
        pof.Int32(1),
        pof.Int64(1),
        pof.BigInteger(1),
        pof.Octet(1),
        pof.Octet(255),
        pof.Float32(1.0),
        pof.Float64(1.0),
        pof.Float64(0.0),
        pof.Float64(-0.0),
        pof.Float32(float("nan")),
        pof.Binary(b"\0\xff"),
        _AccountKey("Ada", 2**53 + 1, "EUR"),
    ]
    if service == "pof":
        # S1 CompositeKey only has a POF serializer.
        keys.append(Key(2**53 + 1, "west"))
    cache = await session.get_cache(f"{service}-{uuid4().hex}")
    frame = session._serializer.serialize_key
    values = {key: pof.Int32(11 + i) for i, key in enumerate(keys)}
    values.update({f"other-{i}": pof.Int32(99) for i in range(32 - len(keys))})
    await cache.put_all(values)
    predicate = Filters.greater(Extractors.identity(), pof.Int32(10))
    query = RepairQuery(cache, predicate)
    entries = cache._view_entries
    received: list[bytes] = []

    async def observed(*, filter: Filter) -> AsyncIterator[Any]:
        assert isinstance(filter, InKeySetFilter)
        stream = await entries(filter=filter)

        async def rows() -> AsyncIterator[Any]:
            async for entry in stream:
                assert entry._key_bytes
                received.append(entry._key_bytes)
                yield entry

        return rows()

    async def verify(batch: list[Any], matches: list[Any]) -> None:
        received.clear()
        result = await query.read(batch)
        expected = {frame(key): values[key] for key in matches}
        assert sorted(received) == sorted(expected)
        assert {identity: row.value for identity, row in result.items()} == expected

    try:
        assert len(await query.read()) == 32
        with patch.object(cache, "_view_entries", observed):
            await verify(keys, keys)
            for key in keys:
                await verify([key], [key])
                await cache.put(key, pof.Int32(0))
                await verify([key], [])
                await cache.remove(key)
                await verify([key], [])
                await cache.put(key, values[key])
            await verify(keys, keys)
    finally:
        await cache.release()
    print(f"verified {len(keys)} restricted repair keys on v{session._protocol_version} POF to {service}")
