# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Bulk identity across cache protocols, storage conversion and independent readers."""

from typing import Any, AsyncIterator
from uuid import uuid4

from coherence import Aggregators, Filters, MapEntry, Processors, Session, pof


async def _check(stream: AsyncIterator[MapEntry[Any, Any]], expected: dict[Any, Any]) -> None:
    rows = [(row.key, row.value) async for row in stream]
    assert len(rows) == len(expected) and dict(rows) == expected, (rows, expected)


async def bulk_targets(session: Session, service: str) -> None:
    cache: Any = await session.get_cache(f"{service}-bulk-{uuid4().hex}")
    number = pof.Int32 if session.format == "pof" else int
    wide = pof.Int64 if session.format == "pof" else int
    data: dict[Any, Any] = {number(1): number(7), "1": number(42), wide(2**53): number(11), wide(2**53 + 1): number(13)}
    selection = set(data)
    try:
        await cache.put_all(data)
        await _check(await cache.get_all(selection | {"absent"}), data)
        await _check(await cache.invoke_all(Processors.extract(), keys=selection), data)
        assert await cache.aggregate(Aggregators.count(), keys=selection) == number(4)
        async with await cache.near() as reader:
            await _check(await reader.get_all(selection), data)
            hits = reader.stats.hits
            await _check(await reader.get_all(selection), data)
            assert reader.stats.hits == hits + len(selection)
        update = {number(1): number(19), "1": number(23)}
        processor = Processors.conditional_put_all(Filters.always(), update)
        _ = [row async for row in await cache.invoke_all(processor, keys=set(update))]
        data.update(update)
        await _check(await cache.get_all(selection), data)
        assert await cache.get(wide(2**53 + 1)) == number(13)
        print(f"verified bulk target v{session._protocol_version} {session.format} to {service}")
    finally:
        await cache.release()
