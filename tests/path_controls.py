# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Key and binary property extraction on the split S2 members."""

import asyncio
from typing import Any
from uuid import uuid4

import grpc

from coherence import Aggregators, CacheOptions, Extractors, Filters, NearCacheOptions, Processors, Session
from coherence.event import MapListener
from coherence.extractor import MultiExtractor, PofUpdater
from coherence.pof import Int32, Int64
from tests.pof_types import Key, NewAccount


async def path_controls(session: Session, service: str, storage: Any) -> None:
    name = f"{service}-{uuid4().hex}"
    cache: Any = await session.get_cache(name)
    extract = Processors.extract
    field = Extractors.pof
    try:
        await cache.put_all({"one": "two", "two": "one"})
        assert await cache.invoke("one", extract(Extractors.key())) == "one"
        length = Int32(3) if session.format == "pof" else 3
        assert await cache.invoke("one", extract(Extractors.key("length()"))) == length
        assert [k async for k in await cache.keys(Filters.equals(Extractors.key(), "one"))] == ["one"]
        if session.format != "pof":
            return

        await cache.clear()
        balance = field(1, Int64)
        update = Processors.update(PofUpdater(1), Int64(43))
        account = NewAccount("EUR", 42, "Ada")
        if service == "java":
            await cache.put("a", account)
            for operation in (extract(balance), update):
                try:
                    await cache.invoke("a", operation)
                except Exception as error:
                    if session._protocol_version == 0:
                        assert isinstance(error, grpc.aio.AioRpcError) and error.code() == grpc.StatusCode.INTERNAL
                    else:
                        assert type(error) is Exception and str(error)
                else:
                    raise AssertionError("Binary property operation succeeded against Java storage")
                assert await cache.get("a") == account
            assert await cache.invoke("a", extract("balance")) == Int64(42)
            return

        key = Key(2**53 + 1, "west")
        other = Key(7, "east")
        await cache.put_all({key: account, other: NewAccount("USD", 13, "Ben")})
        key_id = field(1, Int64).from_key()
        owner = field(0, str)
        assert await cache.invoke(key, extract(Extractors.key("tenant"))) == "west"
        projection = extract(MultiExtractor([key_id, owner, balance]))
        assert await cache.invoke(key, projection) == [Int64(key.id), "Ada", Int64(42)]
        assert [k async for k in await cache.keys(Filters.equals(key_id, Int64(key.id)))] == [key]
        await cache.add_index(balance, ordered=True)
        try:
            rich = Filters.greater(balance, Int64(41))
            assert [k async for k in await cache.keys(rich)] == [key]
            assert await cache.aggregate(Aggregators.max(balance), filter=rich) == Int64(42)
            assert await cache.invoke(key, update) is True
            assert await cache.aggregate(Aggregators.max(balance), filter=rich) == Int64(43)
            # Inspect the stored v2 bytes before asking an independent Java reader.
            stored = storage.request(f"inspect {name} key - -", "VALUE")
            assert stored == session._serializer.serialize(NewAccount("EUR", 43, "Ada")).hex()
            assert storage.request(f"exchange {name} key 43 -", "KEY") == session._serializer.serialize_key(key).hex()
        finally:
            await cache.remove_index(balance)

        assert await cache.invoke("missing", extract(balance)) is None
        assert await cache.invoke(other, extract(field(7))) is None
        assert await cache.invoke(other, extract(field(7, Int32))) == Int32(0)
        assert await cache.invoke(other, Processors.update(PofUpdater(0), None)) is True
        assert await cache.invoke(other, extract(owner)) is None
        assert await cache.get(other) == NewAccount("USD", 13, None)
    finally:
        await cache.release()

    near = NearCacheOptions(mode="invalidate", encoded=True, high_units_memory=1024)
    cache = await session.get_cache(f"pof-{uuid4().hex}", CacheOptions(near_cache_options=near))
    try:
        # Drain the original insert before warming the front.
        inserted = asyncio.Event()
        listener: MapListener[Any, Any] = MapListener().on_inserted(lambda _: inserted.set())
        await cache.add_map_listener(listener, lite=True)
        await cache.put("list", [NewAccount("EUR", 1, "Ada"), account])
        await asyncio.wait_for(inserted.wait(), 10)
        await cache.remove_map_listener(listener)
        path = [0, 1]
        assert await cache.invoke("list", extract(field(path, Int64))) == Int64(1)
        assert await cache.invoke("list", extract(field(path, Int32))) == Int32(1)
        assert await cache.invoke("list", extract(field(path))) == Int32(1)
        raw = cache.encoded()
        before = await raw.get("list")
        assert cache.near_cache_stats.size == 1
        assert await cache.invoke("list", Processors.update(PofUpdater(path), Int64(43))) is True
        assert cache.near_cache_stats.size == 0
        assert await raw.get("list") != before
        assert await cache.get("list") == [NewAccount("EUR", 43, "Ada"), account]
    finally:
        await cache.release()
