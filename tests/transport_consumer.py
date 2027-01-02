# Copyright (c) 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Use three public sessions against the same physical POF caches without test dependencies."""

import asyncio
import tempfile
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any

from coherence import ExtendOptions, NamedCache, Options, ReadResult, Session, Transport, pof
from coherence.aggregator import Aggregators
from coherence.comparator import SafeComparator
from coherence.event import MapListener
from coherence.extractor import Extractors
from coherence.filter import Filters
from tests.extend_peer import Associated, Key, Parcel, compile_peer, lost_confirmation, member, old_model


async def evolve(native: Session, grpc: Session) -> None:
    # Each provider reads the last edit through its own registration.
    left: NamedCache[Any, Any] = await native.get_cache("parcels")
    right: NamedCache[Any, Any] = await grpc.get_cache("parcels")
    for cache in (left, right):
        assert await cache.lookup("missing") == ReadResult(False, None)
        assert await cache.lookup("nullable") == ReadResult(True, None)
        assert await cache.lookup("zero") == ReadResult(True, pof.Int32(0))
        assert await cache.encoded().get("nullable") == pof.PofFrame(b"\x15\x64")
    key = Key("shipment", 9000000001)
    original: Parcel = await left.get(key)
    assert original == Parcel(key.number, "original", True, 12)
    assert await left.put(key, original.with_changes(name="updated")) == original
    changed: Parcel = await right.get(key)
    assert changed == Parcel(key.number, "updated", True, 12)
    assert [changed.data_version_for(level) for level in (8101, 8102, 8103)] == [5, 5, 5]
    assert await right.put(key, changed.with_changes(weight=29)) == changed
    assert await left.get(key) == Parcel(key.number, "updated", True, 29)
    assert await left.encoded().get(key) == await right.encoded().get(key)


async def identities(native: Session, grpc: Session) -> None:
    first, second = Associated("north", 100), Associated("north", 200)
    left: NamedCache[Any, Any] = await native.get_cache("shared-associated")
    right: NamedCache[Any, Any] = await grpc.get_cache("shared-associated")
    assert await right.put(first, pof.Int64(73)) == pof.Int64(71)
    assert await left.put(second, pof.Int64(79)) is None
    for cache in (left, right):
        assert {e.key: e.value async for e in await cache.get_all({first, second})} == {
            first: pof.Int64(73),
            second: pof.Int64(79),
        }
    pager = left.entry_pager(1, comparator=SafeComparator())
    assert [(row.key, row.value) for row in await pager.next()] == [(first, pof.Int64(73))]
    assert [(row.key, row.value) for row in await pager.next()] == [(second, pof.Int64(79))]
    assert await pager.next() == []
    await pager.aclose()
    # Equal as Python integers, distinct as Java keys. Avoid a Python dict.
    left = await native.get_cache("shared-widths")
    right = await grpc.get_cache("shared-widths")
    assert await left.put(pof.Int32(42), "int") is None
    assert await right.put(pof.Int64(42), "long") is None
    assert await right.get(pof.Int32(42)) == "int"
    assert await left.get(pof.Int64(42)) == "long"
    assert {key async for batch in await left.key_pages(1) for key in batch} == {pof.Int32(42), pof.Int64(42)}
    print("Verified native pager and key batches with shared POF associations and widths")


async def exchange(writer: Session, reader: Session) -> None:
    name = "from-" + writer.transport.value
    source: NamedCache[str, Any] = await writer.get_cache(name)
    target: NamedCache[str, Any] = await reader.get_cache(name)
    wide = pof.Int64(9007199254740993)
    await source.put_all({"small": pof.Int64(2), "wide": pof.Int64(41)})
    events: asyncio.Queue[Any] = asyncio.Queue()
    listener = MapListener[str, Any]().on_updated(events.put_nowait)
    await target.add_map_listener(listener, "wide")
    try:
        assert await source.put("wide", wide) == pof.Int64(41)
        event = await asyncio.wait_for(events.get(), 10)
        assert (event.key, event.old, event.new) == ("wide", pof.Int64(41), wide)
    finally:
        await target.remove_map_listener(listener, "wide")
    identity = Extractors.identity()
    assert [k async for k in await target.keys(Filters.greater(identity, pof.Int64(40)))] == ["wide"]
    assert await target.aggregate(Aggregators.long_sum(identity)) == pof.Int64(9007199254740995)
    await target.release()
    fresh: NamedCache[str, Any] = await reader.get_cache(name)
    await target.release()
    assert fresh is not target and await fresh.get("wide") == wide
    assert source.active

    disposable = "destroy-" + name
    owner: NamedCache[str, str] = await writer.get_cache(disposable)
    peer: NamedCache[str, str] = await reader.get_cache(disposable)
    await owner.put("key", "value")
    assert await peer.get("key") == "value"
    await owner.destroy()
    async with asyncio.timeout(10):
        while not peer.destroyed:
            await asyncio.sleep(0.01)
    replacement: NamedCache[str, str] = await reader.get_cache(disposable)
    assert replacement is not peer and await replacement.is_empty()
    assert await fresh.get("wide") == wide


async def mixed(port: int, proxy: int, version: int) -> None:
    async with AsyncExitStack() as stack:
        address = f"127.0.0.1:{port}"
        default = await Session.create(Options(address=address))
        stack.push_async_callback(default.close)
        grpc = await Session.create(
            Options(address=address, transport=Transport.GRPC, ser_format="pof", pof_context=old_model())
        )
        stack.push_async_callback(grpc.close)
        native = await Session.create(
            Options(
                transport=Transport.EXTEND,
                extend=ExtendOptions(port=proxy, plaintext=True),
                ser_format="pof",
                pof_context=old_model(),
            )
        )
        stack.push_async_callback(native.close)
        assert default.format == "json" and native.format == grpc.format == "pof"
        for session in (default, grpc):
            assert session.transport is Transport.GRPC and session.capabilities.grpc_cache_version == version
        caps = native.capabilities
        assert native.transport is Transport.EXTEND and caps.grpc_cache_version is None
        assert (caps.extend_messaging_version, caps.extend_cache_service_version, caps.extend_named_cache_version) == (
            3,
            1,
            11,
        )
        assert caps.supports("is_ready") and caps.supports("entry_pages")
        assert caps.supports("entry_pager") and not caps.supports("ordered_pages")
        text: NamedCache[str, str] = await default.get_cache("shared-text")
        left: NamedCache[str, str] = await native.get_cache("shared-text")
        right: NamedCache[str, str] = await grpc.get_cache("shared-text")
        assert await left.is_ready()
        assert await text.put("hello", "json") == "java"
        assert await left.put("hello", "native") == "json"
        assert await right.put("hello", "both") == "native"
        assert await text.get("hello") == "both"
        await evolve(native, grpc)
        await identities(native, grpc)
        await exchange(native, grpc)
        await exchange(grpc, native)
        observer: NamedCache[str, pof.Int32] = await grpc.get_cache("routes")
        await lost_confirmation(ExtendOptions(port=proxy, plaintext=True), observer, scope="")
        assert await text.get("hello") == "both" and await left.get("hello") == "both"
        assert native.capabilities == caps
        # Alternate which provider closes first. The survivor retains its own handle.
        first, second, survivor = (native, grpc, right) if version else (grpc, native, left)
        await first.close()
        assert first.closed and not second.closed and await survivor.put("hello", "still-open") == "both"
        await second.close()
        assert await text.put("hello", "final") == "still-open"


async def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        compile_peer(Path(tmp))
        for version in (1, 0):
            async with member(Path(tmp), version) as (_, proxy, grpc):
                assert grpc is not None
                await mixed(grpc, proxy, version)
            print(
                f"Verified mixed gRPC v{version} JSON/POF and Extend POF, shared storage and Java readback", flush=True
            )


if __name__ == "__main__":
    asyncio.run(main())
