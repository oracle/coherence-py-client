# Copyright (c) 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Explicit live test for the native Extend cache profile. See tests/fixtures/extend/README.md."""

import asyncio
import hashlib
import os
import subprocess
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any

import pytest

import coherence
from coherence import _extend_operations as op
from coherence import pof
from coherence._extend import Session
from coherence.aggregator import Aggregators
from coherence.extractor import Extractors
from coherence.filter import Filters
from coherence.processor import Processors
from coherence.serialization import PofSerializer
from tests.extend_peer import CORE_SHA256, FIXTURES, Associated, Key, Parcel, compile_peer, member, old_model
from tests.extend_queues import queue_exchange
from tests.extend_topics import topic_exchange


async def exchange(port: int) -> None:
    context = old_model()
    codec = PofSerializer(context)
    async with AsyncExitStack() as stack:
        first = await Session.connect(port, context)
        stack.push_async_callback(first.close)
        second = await Session.connect(port, context)
        stack.push_async_callback(second.close)
        cache = await first.ensure("parcels")
        alias = await first.ensure("parcels")
        other = await second.ensure("parcels")
        assert cache is alias and cache is not other
        assert await cache.lookup("missing") is None
        assert await cache.lookup("nullable") == pof.PofFrame(b"\x15\x64")
        assert await cache.lookup("zero") == pof.PofFrame(b"\x15\x41\x00")

        key = Key("shipment", 9000000001)
        original = await cache.lookup(key)
        assert original is not None
        parcel: Parcel = codec.deserialize(original.data)
        assert parcel == Parcel(key.number, "original", True, 12)
        # The freshly generated CE 26.10 object uses the leaf version on all levels.
        assert [parcel.data_version_for(level) for level in (8101, 8102, 8103)] == [5, 5, 5]
        assert codec.serialize(parcel) == original.data
        updated = parcel.with_changes(name="updated", weight=29)
        await cache.put(key, updated)
        await cache.put("python-null", None)
        await cache.remove("nullable")
        assert await other.lookup("nullable") is None
        assert await other.lookup("python-null") == pof.PofFrame(b"\x15\x64")

        await alias.release()
        with pytest.raises(RuntimeError, match="released"):
            await cache.lookup(key)
        fresh = await first.ensure("parcels")
        assert fresh is not cache
        await cache.release()  # stale alias must not release the replacement
        assert await fresh.lookup(key) == pof.PofFrame(codec.serialize(updated))
        await first.close()
        assert await other.lookup(key) == pof.PofFrame(codec.serialize(updated))
        await other.put("written", "survived")


async def operations(session: coherence.Session, name: str) -> None:
    data: coherence.NamedCache[Any, Any] = await session.get_cache(name)
    await data.clear()
    assert await data.is_empty()
    wide = pof.Int64(9007199254740993)
    await data.put_all({"a": pof.Int32(7), "b": pof.Int32(7), "nullable": None, "wide": wide, "changed": pof.Int32(31)})
    assert await data.size() == 5
    frames = data.encoded()
    encoded_wide = await frames.get("wide")
    assert encoded_wide is not None and await frames.get("missing") is None
    null = pof.PofFrame(bytes.fromhex("1564"))
    assert await frames.get("nullable") == null
    assert await frames.put("copy", null) is None
    await frames.put_all({"copy": encoded_wide})
    assert await frames.put_if_absent("copy", null) == encoded_wide
    assert {r.key: r.value async for r in await frames.get_all({"copy", "nullable", "missing"})} == {
        "copy": encoded_wide,
        "nullable": null,
    }
    assert await data.remove("copy") == wide
    assert await data.contains_entry("nullable", None) and not await data.contains_entry("missing", None)
    assert await data.contains_value(wide)
    found = {r.key: r.value async for r in await data.get_all({"a", "missing", "nullable", "wide"})}
    assert found == {"a": pof.Int32(7), "nullable": None, "wide": wide}
    assert await data.put_if_absent("changed", pof.Int32(50)) == pof.Int32(31)
    assert not await data.replace_mapping("changed", pof.Int32(50), pof.Int32(99))
    assert await data.replace_mapping("changed", pof.Int32(31), pof.Int32(32))
    assert await data.replace("changed", pof.Int32(33)) == pof.Int32(32)
    assert await data.remove_mapping("changed", pof.Int32(33))
    assert await data.put_if_absent("changed", pof.Int32(41)) is None
    write = Processors.conditional_put(Filters.always(), pof.Int32(42))
    assert [r async for r in await data.invoke_all(write, keys=set())] == []
    assert await data.aggregate(Aggregators.count(), keys=set()) == pof.Int32(0)
    assert await data.invoke("changed", Processors.extract()) == pof.Int32(41)
    assert await data.invoke("changed", write.and_then(Processors.extract())) == [None, pof.Int32(42)]
    result = {r.key: r.value async for r in await data.invoke_all(Processors.extract(), keys={"a", "changed"})}
    assert result == {"a": pof.Int32(7), "changed": pof.Int32(42)}
    identity = Extractors.identity()
    assert await data.aggregate(Aggregators.count().and_then(Aggregators.long_sum(identity)), keys={"wide"}) == [
        pof.Int32(1),
        wide,
    ]
    await data.add_index(identity)
    try:
        match = Filters.equals(identity, pof.Int32(7))
        assert {k async for k in await data.keys(match)} == {"a", "b"}
        assert [v async for v in await data.values(Filters.for_keys(match, ["b", "changed"]))] == [pof.Int32(7)]
        ranked = await data.entries_by(identity, match, max_entries=2, max_bytes=1024)
        assert [row.key for row in ranked] == ["a", "b"]
    finally:
        await data.remove_index(identity)
    restored = await data.reconcile(["nullable", "missing", "b", "b"], max_entries=4, max_bytes=1024)
    assert [(r.key, r.value) for r in restored] == [("nullable", None), ("b", pof.Int32(7))]
    provider = session.capabilities.transport.value
    print(f"Verified {provider} bulk, conditional, processor, aggregate, index and query calls")


async def native_operations(session: coherence.Session, monkeypatch: pytest.MonkeyPatch) -> None:
    related: coherence.NamedCache[Any, Any] = await session.get_cache("associated")
    first, second = Associated("north", 100), Associated("north", 200)
    assert await related.get(first) == pof.Int64(71)
    await related.put_all({first: pof.Int64(73), second: pof.Int64(79)})
    assert {r.key: r.value async for r in await related.get_all({first, second})} == {
        first: pof.Int64(73),
        second: pof.Int64(79),
    }

    assert {key async for key in await related.keys()} == {first, second}
    widths: coherence.NamedCache[Any, Any] = await session.get_cache("widths")
    narrow, wide = pof.Int32(42), pof.Int64(42)
    await widths.put_all({narrow: None, wide: "present"})
    assert {k async for k in await widths.keys()} == {narrow, wide}
    selected = Filters.for_keys(Filters.always(), [narrow, pof.Int64(43)])
    assert [k async for k in await widths.keys(selected)] == [narrow]
    assert [k async for k in await widths.keys(Filters.never())] == []

    data: coherence.NamedCache[Any, Any] = await session.get_cache("timers")
    assert not await data.remove_mapping("missing", None)
    assert await data.invoke("missing", Processors.extract()) is None
    assert await data.aggregate(Aggregators.long_sum(Extractors.identity())) is None
    await data.put("nullable", None)
    assert await data.put_if_absent("nullable", pof.Int32(7)) is None
    assert await data.get("nullable") == pof.Int32(7)
    assert await data.replace_mapping("nullable", pof.Int32(7), None)
    assert await data.remove_mapping("nullable", None)
    await data.put("never", pof.Int32(4), ttl=-1)
    assert await data.put_if_absent("never", pof.Int32(5), ttl=1500) == pof.Int32(4)
    await data.put("single", pof.Int32(1), ttl=1500)
    await data.put_all({"bulk": pof.Int32(2)}, ttl=1500)
    assert await data.put_if_absent("absent", pof.Int32(3), ttl=1500) is None
    assert {r.key: r.value async for r in await data.entries()} == {
        "single": pof.Int32(1),
        "bulk": pof.Int32(2),
        "absent": pof.Int32(3),
        "never": pof.Int32(4),
    }
    async with asyncio.timeout(10):
        while {k async for k in await data.keys()} != {"never"}:
            await asyncio.sleep(0.05)

    pages: coherence.NamedCache[pof.Int32, str] = await session.get_cache("pages")
    read_page = op.Traversal.read
    counts: list[int] = []
    sizes: list[int] = []

    def observe(traversal: op.Traversal, response: Any) -> op.Page:
        page = read_page(traversal, response)
        counts.append(len(page.rows))
        sizes.append(len(response.data))
        return page

    with monkeypatch.context() as patch:
        patch.setattr(op.Traversal, "read", observe)
        rows = {r.key: r.value async for r in await pages.entries(by_page=True)}
        assert len(counts) > 1 and len(rows) == sum(counts) == 257
        assert all(value == str(key.value) + "-" + "x" * 4096 for key, value in rows.items())
        query = counts.copy()
        entry_bytes = sum(sizes)
        counts.clear()
        sizes.clear()
        assert {k async for k in await pages.keys()} == set(rows)
        key_bytes = sum(sizes)
        assert key_bytes < 16 * 1024 < 1024 * 1024 < entry_bytes
        counts.clear()

        large: coherence.NamedCache[str, pof.Int32] = await session.get_cache("large-keys")
        names = {k async for k in await large.keys(by_page=True)}
        assert len(counts) > 1 and len(names) == sum(counts) == 257
        assert all(k.partition("-")[2] == "k" * 4096 for k in names)
        print(f"Verified keys-only transfers, {key_bytes} vs {entry_bytes} entry bytes, large keys {counts}")
        counts.clear()
        assert {r.key: r.value async for r in await pages.invoke_all(Processors.extract())} == rows
        assert len(counts) > 1 and sum(counts) == 257
    # Abort between two replies. Java checks the independently stored prefix.
    marker = "changed-" + "x" * 4096
    change = Processors.conditional_put(Filters.always(), marker).and_then(Processors.extract())
    partial = await pages.invoke_all(change)
    assert (await anext(partial)).value == [None, marker]
    await partial.aclose()
    changed = sum([value == marker async for value in await pages.values()])
    assert 0 < changed < len(rows)
    print(f"Verified partial invocation persisted {changed} changes after close")
    print(f"Verified Extend association, expiry and 257 partitions, Query {query}, InvokeFilter {counts}")


async def front_exchange(first: coherence.Session, second: coherence.Session) -> None:
    from coherence.event import MapListener

    writer: coherence.NamedCache[str, Any] = await second.get_cache("front")
    await writer.put("key", "one")
    await writer.put("nil", None)
    options = coherence.NearCacheOptions(mode="refresh", high_units=10)
    cache: coherence.NamedCache[str, Any] = await first.get_cache(
        "front", coherence.CacheOptions(near_cache_options=options)
    )
    async with asyncio.timeout(15):
        seen: asyncio.Queue[Any] = asyncio.Queue()
        owner = MapListener[str, Any](priming=True).on_any(seen.put_nowait)
        selection = Filters.for_keys(Filters.always(), ["key", "nil"])
        await cache.add_map_listener(owner, selection)
        values = [await seen.get(), await seen.get()]
        assert {v.key: v.new for v in values} == {"key": "one", "nil": None}
        assert all(v.priming for v in values)
        await cache.remove_map_listener(owner, selection)
        present = coherence.NearCacheOptions(mode="present", high_units=4)
        async with await cache.encoded().near(present) as frames:
            assert await cache.get("key") == "one"
            assert await cache.get_or_default("nil", "absent") is None
            assert await frames.get("nil") == pof.PofFrame(b"\x15\x64")
            assert await frames.get("missing") is None
            await writer.put("nil", "mapped")
            while await frames.get("nil") == pof.PofFrame(b"\x15\x64"):
                await asyncio.sleep(0.01)
            assert await frames.get("nil") == pof.PofFrame(PofSerializer().serialize("mapped"))
            await writer.put("key", "new")
            while await cache.get("key") != "new":
                await asyncio.sleep(0.01)
            assert cache.near_cache_stats and cache.near_cache_stats.hits
            await cache.put_all({"key": "local"})
            assert await cache.get("key") == "local"
        assert seen.empty()
        await cache.release()
        assert not cache.active
    print("Verified Extend key-set priming, refresh, present and encoded nulls")


async def event_exchange(first: coherence.Session, second: coherence.Session) -> None:
    from coherence.event import MapLifecycleEvent, MapListener

    reader: coherence.NamedCache[str, Any] = await first.get_cache("events")
    writer: coherence.NamedCache[str, Any] = await second.get_cache("events")
    await writer.put("key", "one")
    seen: asyncio.Queue[Any] = asyncio.Queue()
    listener = MapListener[str, Any]().on_any(seen.put_nowait)
    await reader.add_map_listener(listener, "key")
    await reader.add_map_listener(listener)
    primes = []
    async with asyncio.timeout(15):
        for _ in range(2):
            queue: asyncio.Queue[Any] = asyncio.Queue()
            owner = MapListener[str, Any](priming=True).on_any(queue.put_nowait)
            await reader.add_map_listener(owner, "key")
            initial = await queue.get()
            assert initial.new == "one" and initial.priming and initial.synthetic
            primes.append((owner, queue))
        await writer.put("key", "two")
        for events in [seen, *(q for _, q in primes)]:
            update = await events.get()
            assert (update.key, update.old, update.new, update.priming) == ("key", "one", "two", False)
        for owner, queue in primes:
            await reader.remove_map_listener(owner, "key")
        await reader.remove_map_listener(listener, "key")
        await writer.put("other", "three")
        assert (await seen.get()).key == "other" and all(q.empty() for _, q in primes)
        await reader.remove_map_listener(listener)
        await reader.add_map_listener(listener, "expires")
        await writer.put("expires", "temporary", ttl=300)
        assert (await seen.get()).new == "temporary"
        while await writer.contains_key("expires"):
            await asyncio.sleep(0.05)
        deleted = await seen.get()
        assert deleted.expired and deleted.synthetic and deleted.description == "delete"
        await reader.remove_map_listener(listener, "expires")
        projected: asyncio.Queue[Any] = asyncio.Queue()
        projection = await reader.listen_projected(Extractors.identity(), projected.put_nowait)
        await writer.put("other", "changed")
        notification = await projected.get()
        assert notification.old == "three" and notification.new == "changed"
        await projection.close()
        await writer.put("nullable", None)
        async with (
            await reader.key_view(Filters.always()) as keys,
            await reader.extracted_view(Filters.always(), Extractors.identity()) as extracted,
            await reader.projected_view(Filters.always(), str) as local,
        ):
            assert set(await keys.snapshot()) == {"key", "other", "nullable"}
            await writer.put("late", None)
            while not await keys.contains_key("late"):
                await asyncio.sleep(0.01)
            await writer.remove("late")
            while await keys.contains_key("late"):
                await asyncio.sleep(0.01)
            assert await extracted.contains_key("nullable") and await extracted.get("nullable") is None
            assert await extracted.get("key") == await local.get("key") == "two"
        async with await reader.near() as front, await reader.view(Filters.always()) as view:
            assert await front.get("key") == "two" and await view.get("key") == "two"
            await writer.put("key", "four")
            while await front.get("key") != "four" or await view.get("key") != "four":
                await asyncio.sleep(0.01)
            truncated = asyncio.Event()
            reader.on(MapLifecycleEvent.TRUNCATED, lambda name: truncated.set())
            await writer.truncate()
            await truncated.wait()
            await view.wait_ready()
            assert await view.size() == 0 and await front.get("key") is None
        destroyed = asyncio.Event()
        reader.on(MapLifecycleEvent.DESTROYED, lambda name: destroyed.set())
        await writer.destroy()
        await destroyed.wait()
        assert reader.destroyed and writer.destroyed and not reader.active
        assert seen.empty()
    print("Extend listener lifecycle verified")


async def public_exchange(port: int, grpc: int | None, monkeypatch: pytest.MonkeyPatch) -> None:
    options = coherence.Options(
        transport=coherence.Transport.EXTEND,
        extend=coherence.ExtendOptions(port=port, plaintext=True),
        ser_format="pof",
        pof_context=old_model(),
    )
    async with AsyncExitStack() as stack:
        first = await coherence.Session.create(options)
        stack.push_async_callback(first.close)
        second = await coherence.Session.create(options)
        stack.push_async_callback(second.close)
        cache: coherence.NamedCache[Any, Any] = await first.get_cache("parcels")
        alias: coherence.NamedMap[Any, Any] = await first.get_map("parcels")
        other: coherence.NamedCache[Any, Any] = await second.get_cache("parcels")
        assert alias is cache and other is not cache
        assert first.capabilities == coherence.SessionCapabilities(
            coherence.Transport.EXTEND,
            first.capabilities.cache_operations,
            extend_messaging_version=3,
            extend_cache_service_version=1,
            extend_named_cache_version=11,
            extend_endpoint=f"127.0.0.1:{port}",
            extend_generation=1,
        )
        expected = {"get_all", "put_all", "invoke_all", "aggregate", "entries_by", "encoded"}
        assert expected <= first.capabilities.cache_operations
        assert first.capabilities.supports("is_ready")
        assert await alias.lookup("missing") == coherence.ReadResult(False, None)
        assert await cache.lookup("python-null") == coherence.ReadResult(True, None)
        assert await other.lookup("zero") == coherence.ReadResult(True, pof.Int32(0))
        assert await alias.get_or_default("python-null", "absent") is None
        assert await other.get_or_default("missing", "absent") == "absent"
        assert not await cache.contains_key("missing") and await cache.contains_key("python-null")

        assert await cache.put("scratch", "first") is None
        assert await other.put("scratch", None, ttl=0) == "first"
        assert await cache.lookup("scratch") == coherence.ReadResult(True, None)
        assert await cache.put("scratch", "last") is None
        assert await other.remove("scratch") == "last"
        assert await alias.remove("scratch") is None
        assert await alias.is_ready()
        assert cache.active

        key = Key("shipment", 9000000001)
        original: Parcel = await cache.get(key)
        assert original == Parcel(key.number, "updated", True, 29)
        changed = original.with_changes(weight=31)
        previous: Parcel = await cache.put(key, changed)
        assert previous == original and previous.data_version_for(8102) == 5
        await alias.release()
        assert cache.released and not cache.destroyed
        fresh: coherence.NamedCache[Any, Any] = await first.get_cache("parcels")
        await cache.release()
        assert fresh is not cache and await fresh.get(key) == changed
        await event_exchange(first, second)
        await front_exchange(first, second)
        await operations(first, "operations")
        await native_operations(first, monkeypatch)
        await topic_exchange(first, second, monkeypatch)
        if grpc:
            client = await coherence.Session.create(
                coherence.Options(
                    address=f"127.0.0.1:{grpc}", ser_format="pof", pof_context=old_model(), ready_timeout_seconds=5
                )
            )
            stack.push_async_callback(client.close)
            await operations(client, "grpc-operations")
        await first.close()
        assert fresh.released and other.active
        assert await other.put(key, previous) == changed
        assert await other.get("written") == "survived"
    print("Verified public Extend sessions, previous values, null presence and reacquisition")


@pytest.mark.asyncio
async def test_java_extend(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    compile_peer(tmp_path)
    async with member(tmp_path) as (peer, proxy, grpc):
        await exchange(proxy)
        await public_exchange(proxy, grpc, monkeypatch)
        await queue_exchange(proxy, peer, monkeypatch, old_model())
    print(f"Verified native Extend, CE 26.10 {CORE_SHA256}, Java storage readback and exit {peer.returncode}")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "variable, version, digest",
    [
        ("EXTEND_COHERENCE_V10_JAR", 10, "a8fd356687c41e3654edf6b549badbe1e93a6bc4d251d74438a731a71a6efa9a"),
        ("EXTEND_COHERENCE_V11_JAR", 11, "4353be734cad788209355a5f369e5551d5bbb43ec9d02d731791e0258063b403"),
        ("EXTEND_COHERENCE_JAR", 11, CORE_SHA256),
    ],
)
async def test_java_readiness(tmp_path: Path, variable: str, version: int, digest: str) -> None:
    if variable not in os.environ:
        pytest.skip(f"Set {variable} for the stock NamedCache {version} test")
    jar = Path(os.environ[variable]).resolve(strict=True)
    assert hashlib.sha256(jar.read_bytes()).hexdigest() == digest
    subprocess.run(
        ["javac", "-proc:none", "-cp", jar, "-d", tmp_path, FIXTURES / "ReadyPeer.java"], check=True, timeout=30
    )
    async with member(tmp_path, readiness_jar=jar) as (peer, port, _):
        options = coherence.Options(
            transport=coherence.Transport.EXTEND,
            extend=coherence.ExtendOptions(port=port, plaintext=True),
            ser_format="pof",
        )
        session = await coherence.Session.create(options)
        try:
            caps = session.capabilities
            assert caps.extend_named_cache_version == version
            assert caps.supports("is_ready") == (version == 11)
            cache: coherence.NamedCache[str, pof.Int32] = await session.get_cache("available")
            empty: coherence.NamedMap[str, pof.Int32] = await session.get_map("no-storage")
            for handle in (cache, empty):
                if version == 10:
                    with pytest.raises(coherence.OperationNotSupportedError):
                        await handle.is_ready()
                else:
                    assert await handle.is_ready() is (handle is cache)
            assert await cache.get("key") == pof.Int32(42)
            assert await cache.put("key", pof.Int32(43)) == pof.Int32(42)
            assert session.capabilities == caps
            await cache.release()
            with pytest.raises(RuntimeError, match="released"):
                await cache.is_ready()
        finally:
            await session.close()
    print(f"Verified cache readiness, NamedCache {version}, {digest}, Java readback and exit {peer.returncode}")
