# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Cross-check dirty-key repairs against independent backing queries in the shared JVM fixture."""

import asyncio
from typing import Any
from uuid import uuid4

from coherence import Extractors, Filters, Session, _pof
from coherence._repair import RepairQuery
from tests.pof_types import Key
from tests.unit.pof_manifest import load_manifest


async def repair_queries(session: Session, writer: Session, service: str) -> None:
    name = f"{service}-{uuid4().hex}"
    cache = await session.get_cache(name)
    producer = await writer.get_cache(name)
    frame = session._serializer.serialize_key
    number = _pof.Int32 if session.format == "pof" else int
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
        keys.append(_pof.Int64(1))
    values = [None, False, number(0), number(7)]
    for key, value in zip(keys, values):
        await producer.put(key, value)
    matches = await all_entries.read(keys + ["absent"])
    assert len(matches) == len(keys)
    for key, value in zip(keys, values):
        row = matches[frame(key)]
        assert type(row.key) is type(key) and row.key == key
        assert type(row.value) is type(value) and row.value == value

    # These legal cache keys are outside the verified nested conversion subset.
    special: Any = 2**32
    if session.format == "pof":
        # S1's composite record has a POF serializer only. Use a serializable Short for Java storage.
        special = Key(2**53 + 1, "west") if service == "pof" else _pof.Int16(9)
    await producer.put(special, number(44))
    subset = await all_entries.read([special, "absent"])
    assert list(subset) == [frame(special)] and subset[frame(special)].value == number(44)
    print(f"verified repair, expiry, presence and rescan on v{session._protocol_version} {session.format} to {service}")
