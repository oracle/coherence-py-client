# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Confirmed writes, observed independently through a second session."""

import asyncio
import hashlib
from pathlib import Path
from typing import Any
from uuid import uuid4
from zipfile import ZipFile

from coherence import CacheOptions, NearCacheOptions, PofFrame, Session, pof

# oracle/coherence#255. Same affected ConverterMap classes as Go #256.
# Only exclude the affected mixed batch on these exact server classes.
_AFFECTED = {
    "fe775c9ba2bcab41ecc6e0abe73fff18559028bbceb9caebf7df7b3d8e40a68e",
    "6296708b700656d648bb17a204a3fb57032bb7aa4317d6f2212ad1d140650123",
    "197f08ba11ae711433c10fa5170d57ee5196071d4b0cb801993ab87840c8d1c3",
}


async def write_bundles(session: Session, writer: Session, service: str, core: Path) -> None:
    name = f"{service}-{uuid4().hex}"
    opts = NearCacheOptions(mode="invalidate", high_units=10)
    cache: Any = await session.get_cache(name, CacheOptions(near_cache_options=opts))
    peer = await writer.get_cache(name)
    native = session.format == "pof"
    v = session._protocol_version
    left, right = (pof.Int32(1), pof.Int64(1)) if native else (True, 1)
    metadata = (("x-write-test", "one"),)
    try:
        async with asyncio.timeout(30), await cache.near() as reader:
            await peer.put(left, "seed")
            assert await cache.get(left) == await reader.get(left) == "seed"
            async with cache.write_bundler(max_size=2, delay_millis=25) as writes:
                assert await asyncio.gather(writes.put(left, "first"), writes.put(right, "other")) == [None, None]
                assert await peer.get(left) == await cache.get(left) == await reader.get(left) == "first"
                assert await peer.get(right) == "other"
                await asyncio.gather(writes.put(left, "again"), writes.remove(right), writes.put(left, "final"))
                assert await peer.get(left) == "final" and not await peer.contains_key(right)
                await asyncio.gather(writes.remove(left), writes.remove("absent"))
                assert not await peer.contains_key(left) and await reader.get(left) is None
                await writes.put("private", "sent", metadata=metadata)
                assert await peer.get("private") == "sent"
                await writes.remove("private", metadata=metadata)
                assert not await peer.contains_key("private")
                if v == 0:
                    await asyncio.gather(writes.put("a", "a", 60000), writes.put("b", "b", 60000))
                    assert await peer.get("a") == "a" and await peer.get("b") == "b"
                else:
                    try:
                        await writes.put("a", "blocked", 60000)
                    except ValueError as error:
                        assert "nonzero TTL" in str(error)
                    else:
                        raise AssertionError("v1 accepted bulk expiry")
                    assert not await peer.contains_key("a")
            assert writes.closed
            if native:
                async with cache.encoded().write_bundler(max_size=2, delay_millis=25) as raw:
                    null = PofFrame(bytes.fromhex("1564"))
                    value = PofFrame(session._serializer.serialize("value"))
                    await asyncio.gather(raw.put("raw", value), raw.put("null", null))
                    assert await peer.encoded().get("raw") == value
                    assert await peer.encoded().get("null") == null
                    await asyncio.gather(raw.remove("raw"), raw.remove("null"))
                    assert not await peer.contains_key("raw") and not await peer.contains_key("null")
                with ZipFile(core) as jar:
                    digest = hashlib.sha256(
                        jar.read("com/tangosol/util/ConverterCollections$ConverterMap.class")
                    ).hexdigest()
                if v == 0 or service == "pof" or digest not in _AFFECTED:
                    binary = pof.Binary(b"\0\xff")
                    await cache.clear()
                    async with cache.write_bundler(max_size=2, delay_millis=5000) as mixed:
                        await asyncio.gather(mixed.put("one", pof.Int32(11)), mixed.put(binary, pof.Int32(12)))
                    assert await peer.get("one") == pof.Int32(11) and await peer.get(binary) == pof.Int32(12)
                    entries = {row._key_bytes: row.value async for row in await peer.entries()}
                    assert entries == {
                        session._serializer.serialize_key(k): pof.Int32(i) for k, i in (("one", 11), (binary, 12))
                    }
                    print(f"verified mixed write on v{v} to {service} with {digest}")
            await cache.put("reuse", "ok")
            assert await peer.get("reuse") == "ok"
    finally:
        await cache.release()
        await peer.release()
    print(f"verified write bundles on v{v} {session.format} to {service}")
