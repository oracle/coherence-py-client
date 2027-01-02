# Copyright (c) 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Explicit live test for the native Extend cache profile. See tests/fixtures/extend/README.md."""

import asyncio
import hashlib
import os
import subprocess
from collections.abc import Iterator
from contextlib import AsyncExitStack, contextmanager
from pathlib import Path
from typing import Any

import pytest

import coherence
from coherence import _extend_operations as op
from coherence import _extend_wire, pof
from coherence._extend import Session
from coherence.aggregator import Aggregators
from coherence.comparator import InverseComparator, SafeComparator
from coherence.event import MapEvent, MapListener
from coherence.extractor import Extractors
from coherence.filter import Filters
from coherence.processor import Processors
from coherence.serialization import PofSerializer
from tests.extend_continuous import profile as continuous_profile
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
    # Batch across transfer boundaries, including a short last batch. This
    # is a single ordinary query and uses no LimitFilter cookie.
    batches = [batch async for batch in await pages.entry_pages(128)]
    assert [len(batch) for batch in batches] == [128, 128, 1]
    assert {row.key: row.value for batch in batches for row in batch} == rows
    print("Verified 257 native entries in batches across ordinary transfer boundaries")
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


async def writable_exchange(first: coherence.Session, second: coherence.Session) -> None:
    n = pof.Int32
    result = coherence.ViewWriteResult
    data: coherence.NamedCache[Any, Any] = await first.get_cache("guarded", coherence.CacheOptions(default_expiry=-1))
    observer: coherence.NamedCache[Any, Any] = await second.get_cache("guarded")
    await observer.put("excluded", n(-2))
    eligible = Filters.like(Extractors.key(), "west-%")
    async with await data.writable_view(eligible) as keys:
        with pytest.raises(ValueError, match="expiry"):
            await keys.put("west-1", n(5))
        assert await keys.put_returning("west-1", None, ttl=0) == result(True, False, None)
        assert await observer.lookup("west-1") == coherence.ReadResult(True, None)
        assert await keys.put_returning("west-1", n(27), ttl=0) == result(True, True, None)
        assert await keys.put_all([("west-2", n(33)), ("excluded", n(33))], ttl=0) == (True, False)
        assert await keys.remove_returning("excluded") == result(False, False, None)
        assert await keys.remove_returning("west-2") == result(True, True, n(33))
        assert not await keys.remove("west-2")
        assert await observer.get("excluded") == n(-2)

    positive = Filters.greater(Extractors.identity(), n(0))
    async with await data.updating_view(positive) as current:
        assert await current.get("west-1") == n(27)
        await observer.put("west-1", n(-1))
        assert await current.put_returning("west-1", n(88), ttl=0) == result(False, False, None)
        assert not await current.put("missing", n(30), ttl=0)
        assert not await current.remove("west-1")
        assert await observer.get("west-1") == n(-1)
        await observer.put("west-1", n(29))
        assert await current.put_returning("west-1", n(-3), ttl=0) == result(True, True, n(29))
        assert await observer.get("west-1") == n(-3)

    async with await data.proposed_view(positive.And(eligible)) as scoped:
        with pytest.raises(ValueError, match="expiry"):
            await scoped.put("west-1", n(42))
        assert not await scoped.put("excluded", n(41), ttl=0)
        assert await scoped.put_returning("west-1", n(42), ttl=0) == result(True, False, None)
        assert await observer.get("west-1") == n(42)

    async with await data.proposed_view(positive) as proposals:
        with pytest.raises(ValueError):
            await proposals.put_all([("west-1", n(81)), ("invalid", n(-1))])
        assert await observer.get("west-1") == n(42)
        assert await proposals.put("timed", n(43), ttl=1000)
        assert await observer.get("timed") == n(43)
        assert await proposals.put_all([("other", n(77)), ("clear", n(76))]) == (True, True)
        assert await proposals.clear(keys=["clear", "excluded"]) == ("clear",)
        async with asyncio.timeout(6):
            while await observer.contains_key("timed"):
                await asyncio.sleep(0.02)
        proposals.make_read_only()
        with pytest.raises(PermissionError):
            await proposals.remove("other")

    await observer.put("nullable", None)
    async with await data.updating_view(Filters.present()) as members:
        assert await members.put_returning("nullable", None, ttl=0) == result(True, True, None)
        assert await members.invoke("other", Processors.extract()) == n(77)
        rows = await members.invoke_all(Processors.extract(), filter=eligible)
        assert [(r.key, r.value) for r in rows] == [("west-1", n(42))]
        await data.release()
        with pytest.raises(RuntimeError):
            await members.remove("other")
    assert await observer.get("other") == n(77)
    records: coherence.NamedCache[Any, Any] = await first.get_cache("guarded-records")
    remote: coherence.NamedCache[Any, Any] = await second.get_cache("guarded-records")
    rule = Filters.greater(Extractors.pof(1, pof.Int64), pof.Int64(40))
    async with await records.proposed_view(rule, record=True) as products:
        with pytest.raises(ValueError):
            await products.put("item", Key("east", 39))
        assert await products.put("item", Key("east", 41))
        assert await products.put_returning("item", Key("east", 42)) == result(True, True, Key("east", 41))
        assert await remote.get("item") == Key("east", 42)
    print("Verified Extend guarded views, independent writers, prior membership, expiry and POF proposals")


@contextmanager
def hold_reply(first: coherence.Session, monkeypatch: pytest.MonkeyPatch) -> Iterator[asyncio.Event]:
    """Pause after the physical reply arrives but before the client can consume it."""
    connection: Session = getattr(first, "_connection")
    response = connection._response
    held = asyncio.Event()

    async def barrier() -> _extend_wire.Response:
        reply = await response()
        held.set()
        await asyncio.Event().wait()
        return reply

    with monkeypatch.context() as patch:
        patch.setattr(connection, "_response", barrier)
        yield held


async def held_view(first: coherence.Session, second: coherence.Session, monkeypatch: pytest.MonkeyPatch) -> None:
    data: coherence.NamedCache[str, pof.Int32] = await first.get_cache("held-view")
    observer: coherence.NamedCache[str, pof.Int32] = await second.get_cache("held-view")
    await observer.put("key", pof.Int32(76))
    async with asyncio.timeout(15), await data.writable_view(Filters.always()) as view:
        with hold_reply(first, monkeypatch) as held:
            task = asyncio.create_task(view.put_returning("key", pof.Int32(77)))
            await held.wait()
            assert await observer.put("key", pof.Int32(78)) == pof.Int32(77)
            view.make_read_only()
            task.cancel()
            with pytest.raises(asyncio.CancelledError) as cancelled:
                await task
            assert isinstance(cancelled.value.__cause__, coherence.WriteOutcomeUnknown)
        await view.wait_ready()
        assert view.metrics.resync_count >= 1 and view.read_only
        assert await view.get("key") == pof.Int32(78)
        with pytest.raises(PermissionError):
            await view.put("key", pof.Int32(79))
        assert await observer.get("key") == pof.Int32(78)
    print("Verified applied guarded write cancellation, read-only recovery and no replay")


async def bundle_exchange(first: coherence.Session, second: coherence.Session) -> None:
    opts = coherence.CacheOptions(default_expiry=1500)
    data: coherence.NamedCache[Any, Any] = await first.get_cache("bundles", opts)
    observer: coherence.NamedCache[Any, Any] = await second.get_cache("bundles")
    assert first.capabilities.supports("read_bundler") and first.capabilities.supports("write_bundler")
    left, right = Associated("same", 100), Associated("same", 200)
    wide = pof.Int64(9007199254740993)
    async with data.write_bundler(max_size=4, delay_millis=5) as writer:
        await asyncio.gather(writer.put(left, wide, 0), writer.put(right, None, 0))
        await asyncio.gather(writer.put("expires", "temporary"), writer.put("scratch", "temporary"))
        await asyncio.gather(writer.put("order", "first", -1), writer.put("order", "last", -1))
        assert await observer.get("scratch") == "temporary"
        assert await observer.get("expires") == "temporary"
        await asyncio.gather(writer.remove("missing"), writer.remove("scratch"))
        assert not await observer.contains_key("scratch")

    async with data.read_bundler(max_size=4, delay_millis=1000) as reader:
        values = await asyncio.gather(*(reader.get(k) for k in (left, right, left, "missing")))
        assert values == [
            coherence.ReadResult(True, wide),
            coherence.ReadResult(True, None),
            coherence.ReadResult(True, wide),
            coherence.ReadResult(False, None),
        ]
    async with data.encoded().read_bundler(max_size=2, delay_millis=1000) as raw:
        mapped, absent = await asyncio.gather(raw.get(right), raw.get("scratch"))
        assert mapped.present and mapped.value == pof.PofFrame(bytes.fromhex("1564"))
        assert not absent.present
    async with data.encoded().write_bundler(max_size=1, delay_millis=1) as encoded:
        assert mapped.value is not None
        await encoded.put("copy", mapped.value, 0)
    async with asyncio.timeout(10):
        while await observer.contains_key("expires"):
            await asyncio.sleep(0.05)
    assert await observer.lookup("copy") == coherence.ReadResult(True, None)
    assert await observer.get("order") == "last"
    await data.release()
    print("Verified Extend bundles, association, typed and encoded null, expiry, ordering and removal")


async def held_bundle(first: coherence.Session, second: coherence.Session, monkeypatch: pytest.MonkeyPatch) -> None:
    data: coherence.NamedCache[str, str] = await first.get_cache("held-bundle")
    observer: coherence.NamedCache[str, str] = await second.get_cache("held-bundle")
    await observer.put_all({"one": "before", "two": "before", "other": "untouched"})
    options = coherence.NearCacheOptions(mode="none", ttl=60000, high_units=5)
    async with (
        asyncio.timeout(15),
        await data.near(options) as typed,
        await data.encoded().near(options) as encoded,
        data.write_bundler(max_size=2, delay_millis=1000) as writer,
    ):
        for key in ("one", "two", "other"):
            assert await typed.get(key) == await observer.get(key)
            assert await encoded.get(key) == await observer.encoded().get(key)
        assert typed.stats.size == encoded.stats.size == 3
        # Keep a stale listener-free value in both fronts. A bundled read
        # must go to storage and leave both local readers alone.
        await observer.put("one", "new")
        async with data.read_bundler(max_size=1, delay_millis=1) as reader:
            assert await reader.get("one") == coherence.ReadResult(True, "new")
        assert await typed.get("one") == "before"
        with hold_reply(first, monkeypatch) as held:
            first_write = asyncio.create_task(writer.put("one", "applied"))
            sibling = asyncio.create_task(writer.put("two", "applied"))
            await held.wait()
            assert typed.stats.size == encoded.stats.size == 1
            assert await observer.get("one") == await observer.get("two") == "applied"
            first_write.cancel()
            with pytest.raises(asyncio.CancelledError) as cancelled:
                await first_write
            assert isinstance(cancelled.value.__cause__, coherence.WriteOutcomeUnknown)
            assert not sibling.done()
            await writer.close()
            with pytest.raises(coherence.WriteOutcomeUnknown):
                await sibling
        assert not first.is_ready()
        await observer.put("one", "later")
        assert await data.get("one") == "later"
        assert await typed.get("one") == "later"
        assert await encoded.get("one") == await observer.encoded().get("one")
    await data.release()
    print("Verified applied Extend bundle cancellation, exact near fences, lost confirmation and no replay")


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
            pager = reader.key_pager(1)
            assert len(await pager.next()) == 1
            batches = await reader.entry_pages(1)
            assert len(await anext(batches)) == 1
            await writer.truncate()
            await truncated.wait()
            with pytest.raises(ConnectionError, match="truncate"):
                await pager.next()
            with pytest.raises(ConnectionError, match="truncate"):
                await anext(batches)
            assert await pager.page(0) == []
            print("Verified native LimitFilter and buffered batch invalidation after peer truncate")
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
            extend_cache_service_version=2,
            extend_named_cache_version=13,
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
        await writable_exchange(first, second)
        await held_view(first, second, monkeypatch)
        await bundle_exchange(first, second)
        await held_bundle(first, second, monkeypatch)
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


async def numbered_pages(cache: coherence.NamedCache[str, pof.Int32], version: int) -> None:
    two = pof.Int32(2)
    await cache.put_all({"a": two, "b": two, "c": two, "d": pof.Int32(3), "e": pof.Int32(4)})
    await cache.put("nullable", None)
    keys = {"key", "one", "a", "b", "c", "d", "e", "nullable"}
    for pager in (cache.entry_pager(2), cache.key_pager(2)):
        chunks = [await pager.next() for _ in range(4)]
        assert all(len(chunk) == 2 for chunk in chunks)
        assert {row if isinstance(row, str) else row.key for chunk in chunks for row in chunk} == keys
        assert await pager.next() == await pager.next() == []
        assert len(await pager.previous()) == 2
        assert len(await pager.page(0)) == 2
        await pager.aclose()
    tied = Filters.equals(Extractors.identity(), two)
    assert set(await cache.key_pager(5, tied).next()) == {"a", "b", "c"}
    assert await cache.key_pager(1, Filters.equals(Extractors.key(), "absent")).next() == []
    assert await cache.value_pager(1, Filters.equals(Extractors.key(), "nullable")).next() == [None]
    expected = [None, pof.Int32(1), two, two, two, pof.Int32(3), pof.Int32(4), pof.Int32(43)]
    values = cache.value_pager(3, comparator=SafeComparator())
    assert await values.next() == expected[:3]
    assert await values.next() == expected[3:6]
    assert await values.next() == expected[6:]
    assert await values.next() == []
    assert await values.previous() == expected[3:6]
    assert await values.page(3) == []
    assert await values.page(0) == expected[:3]
    with pytest.raises(coherence.OperationNotSupportedError):
        cache.value_pager(3, comparator=SafeComparator(null_first=False))
    entries = cache.entry_pager(5, comparator=InverseComparator())
    assert [row.value for row in await entries.next()] == expected[::-1][:5]
    assert [row.value for row in await entries.next()] == expected[::-1][5:]
    assert {r.key for r in await cache.entry_pager(4, tied, SafeComparator()).next()} == {"a", "b", "c"}
    assert [len(batch) async for batch in await cache.value_pages(3)] == [3, 3, 2]
    for name in keys - {"key", "one"}:
        await cache.remove(name)
    print(f"Verified native LimitFilter cookies, ordered candidates, ties and navigation on NamedCache {version}")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "variable, version, digest",
    [
        ("EXTEND_COHERENCE_V10_JAR", 10, "a8fd356687c41e3654edf6b549badbe1e93a6bc4d251d74438a731a71a6efa9a"),
        ("EXTEND_COHERENCE_V11_JAR", 11, "4353be734cad788209355a5f369e5551d5bbb43ec9d02d731791e0258063b403"),
        ("EXTEND_COHERENCE_V12_JAR", 12, "a74e7c68e78350076a94713cac6751409fb093e4ea03140fd6b73806260a1fc9"),
        ("EXTEND_COHERENCE_JAR", 13, CORE_SHA256),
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
            assert caps.extend_cache_service_version == (2 if version >= 12 else 1)
            assert caps.supports("is_ready") == (version >= 11)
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
            async with cache.write_bundler(max_size=2, delay_millis=5) as writer:
                await asyncio.gather(writer.put("one", pof.Int32(1)), writer.put("two", pof.Int32(2)))
                async with cache.read_bundler(max_size=3, delay_millis=5) as reader:
                    results = await asyncio.gather(reader.get("one"), reader.get("two"), reader.get("absent"))
                    assert results == [
                        coherence.ReadResult(True, pof.Int32(1)),
                        coherence.ReadResult(True, pof.Int32(2)),
                        coherence.ReadResult(False, None),
                    ]
                await asyncio.gather(writer.remove("two"), writer.remove("absent"))
                assert not await cache.contains_key("two")
                if version == 10:
                    with pytest.raises(coherence.OperationNotSupportedError, match="PutAllWithExpiry"):
                        await writer.put("unsupported", pof.Int32(3), ttl=-1)
                    await writer.put("one", pof.Int32(1), ttl=0)
                else:
                    await writer.put("one", pof.Int32(1), ttl=-1)
                    await writer.put("temp", pof.Int32(3), ttl=1000)
                    assert await cache.contains_key("temp")
                    async with asyncio.timeout(10):
                        while await cache.contains_key("temp"):
                            await asyncio.sleep(0.05)
            assert session.capabilities == caps
            print(f"Verified bundled GetAll, PutAll and confirmed removals on NamedCache {version}")
            async with await cache.writable_view(Filters.equals(Extractors.key(), "check")) as keys:
                assert await keys.put("check", None)
                assert not await keys.put("one", None)
                assert await keys.remove_returning("check") == coherence.ViewWriteResult(True, True, None)
            async with await cache.updating_view(Filters.present()) as current:
                assert await current.put("one", pof.Int32(2))
                assert not await current.put("absent", pof.Int32(4))
            async with await cache.proposed_view(Filters.greater(Extractors.identity(), pof.Int32(0))) as proposals:
                assert await proposals.put_returning("one", pof.Int32(1)) == coherence.ViewWriteResult(
                    True, True, pof.Int32(2)
                )
            print(f"Verified three guarded view policies on NamedCache {version}")
            await numbered_pages(cache, version)
            await continuous_profile(cache, version)
            await cache.release()
            with pytest.raises(RuntimeError, match="released"):
                await cache.is_ready()
        finally:
            await session.close()
    print(f"Verified cache readiness, NamedCache {version}, {digest}, Java readback and exit {peer.returncode}")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "variable, digest",
    [
        ("EXTEND_COHERENCE_V12_JAR", "a74e7c68e78350076a94713cac6751409fb093e4ea03140fd6b73806260a1fc9"),
        ("EXTEND_COHERENCE_JAR", CORE_SHA256),
    ],
)
async def test_java_tracing(tmp_path: Path, variable: str, digest: str) -> None:
    if variable not in os.environ or "EXTEND_OTEL_DIR" not in os.environ:
        pytest.skip(f"Set {variable} and EXTEND_OTEL_DIR for the Java tracing test")
    jar = Path(os.environ[variable]).resolve(strict=True)
    assert hashlib.sha256(jar.read_bytes()).hexdigest() == digest
    observer = FIXTURES / "tracing"
    jars = []
    for line in (observer / "jars.sha256").read_text().splitlines():
        expected, name = line.split()
        library = (Path(os.environ["EXTEND_OTEL_DIR"]) / name).resolve(strict=True)
        assert hashlib.sha256(library.read_bytes()).hexdigest() == expected
        jars.append(str(library))
    extra = os.pathsep.join(jars)
    spi = tmp_path / "META-INF" / "services"
    spi.mkdir(parents=True)
    provider = "io.opentelemetry.sdk.autoconfigure.spi.traces.ConfigurableSpanExporterProvider"
    (spi / provider).write_text("sample.TracePeer\n")
    subprocess.run(
        ["javac", "-proc:none", "-cp", str(jar) + os.pathsep + extra, "-d", tmp_path, observer / "TracePeer.java"],
        check=True,
        timeout=30,
    )
    async with member(tmp_path, readiness_jar=jar, trace_jars=extra) as (peer, port, _):
        options = coherence.Options(
            transport=coherence.Transport.EXTEND,
            extend=coherence.ExtendOptions(port=port, plaintext=True),
            ser_format="pof",
        )
        session = await coherence.Session.create(options)
        try:
            assert session.capabilities.extend_cache_service_version == 2
            assert session.capabilities.extend_named_cache_version == (13 if variable == "EXTEND_COHERENCE_JAR" else 12)
            span = await trace_exchange(session)
        finally:
            await session.close()
        # Java follows this specific MapEvent.post span back to the caller via storage.
        assert peer.stdin
        peer.stdin.write(span.encode("ascii") + b"\n")
        await peer.stdin.drain()
    print(f"Verified Java trace parents, event ancestry, isolated bundles and untraced reuse, {digest}, exit 0")


async def trace_exchange(session: coherence.Session) -> str:
    root = "00-4bf92f3577b34da6a3ce929d0e0e4736-"

    def parent(number: int):
        return coherence.extend_trace(f"{root}{number:016x}-01", "python=proof")

    events: asyncio.Queue[MapEvent[str, pof.Int32]] = asyncio.Queue()
    listener = MapListener[str, pof.Int32]().on_any(events.put_nowait)
    with parent(1):
        cache: coherence.NamedCache[str, pof.Int32] = await session.get_cache("available")
        await cache.add_map_listener(listener, "key")
    with parent(2):
        assert await cache.put("key", pof.Int32(42)) is None
    event = await asyncio.wait_for(events.get(), 5)
    assert event.new == pof.Int32(42) and event.extend_trace is not None
    remote, state = event.extend_trace
    assert remote.startswith(root) and state == "python=proof"
    with parent(3):
        assert await cache.get("key") == pof.Int32(42)
    assert await cache.put("key", pof.Int32(43)) == pof.Int32(42)
    other = await asyncio.wait_for(events.get(), 5)
    assert other.new == pof.Int32(43)
    if other.extend_trace:  # Java can independently start a new trace.
        assert not other.extend_trace[0].startswith(root) and not other.extend_trace[1]
    with parent(4):
        await cache.remove_map_listener(listener, "key")
    with parent(6):
        await cache.add_map_listener(listener)
    with parent(7):
        await cache.remove_map_listener(listener)
    async with cache.write_bundler(max_size=2, delay_millis=60000) as writer:
        with parent(8):
            await writer.put("other", pof.Int32(44))
    async with cache.read_bundler(max_size=2, delay_millis=60000) as reader:
        with parent(9):
            assert await reader.get("other") == coherence.ReadResult(True, pof.Int32(44))
    with parent(5):
        await cache.destroy()
    return remote[36:52]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "variable, digest",
    [
        ("EXTEND_COHERENCE_V10_JAR", "a8fd356687c41e3654edf6b549badbe1e93a6bc4d251d74438a731a71a6efa9a"),
        ("EXTEND_COHERENCE_V11_JAR", "4353be734cad788209355a5f369e5551d5bbb43ec9d02d731791e0258063b403"),
        ("EXTEND_COHERENCE_V12_JAR", "a74e7c68e78350076a94713cac6751409fb093e4ea03140fd6b73806260a1fc9"),
        ("EXTEND_COHERENCE_JAR", CORE_SHA256),
    ],
)
async def test_java_restricted_membership(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, variable: str, digest: str
) -> None:
    from coherence._repair import RepairQuery
    from coherence.view import _ViewBase

    if variable not in os.environ:
        pytest.skip(f"Set {variable} for the restricted membership proof")
    jar = Path(os.environ[variable]).resolve(strict=True)
    assert hashlib.sha256(jar.read_bytes()).hexdigest() == digest
    subprocess.run(
        ["javac", "-proc:none", "-cp", jar, "-d", tmp_path, FIXTURES / "MembershipPeer.java"],
        check=True,
        timeout=30,
    )
    failures: list[object] = []
    async with member(tmp_path, readiness_jar=jar, membership=True) as (peer, port, _):
        options = coherence.Options(
            transport=coherence.Transport.EXTEND,
            extend=coherence.ExtendOptions(port=port, plaintext=True),
            ser_format="pof",
        )
        async with AsyncExitStack() as stack:
            reader = await coherence.Session.create(options)
            stack.push_async_callback(reader.close)
            writer = await coherence.Session.create(options)
            stack.push_async_callback(writer.close)
            cache = await reader.get_cache("available")
            other = await writer.get_cache("available")
            selector = Filters.for_keys(Filters.always(), ["nullable", "absent-355"])
            keys = [k async for k in await cache.keys(selector)]
            batches = [k for batch in [b async for b in await cache.key_pages(1, selector)] for k in batch]
            entries = {e.key: e.value async for e in await cache.entries(selector)}
            assert entries == {"nullable": None}
            assert not (await other.lookup("absent-355")).present
            if keys != ["nullable"] or batches != ["nullable"]:
                failures.append(("keys", keys, batches))
            null_selector = Filters.for_keys(Filters.is_none(Extractors.identity()), ["nullable", "absent-355"])
            assert [k async for k in await cache.keys(null_selector)] == ["nullable"]
            for width in (pof.Int32, pof.Int64):
                numeric = Filters.for_keys(Filters.always(), [width(42), "absent-355"])
                selected = [k async for k in await cache.keys(numeric)]
                assert selected == [width(42)] and type(selected[0]) is width
            for extracted in (False, True):
                await other.put("absent-355", pof.Int32(7))
                scanned, deleted, proceed = asyncio.Event(), asyncio.Event(), asyncio.Event()
                reads = []
                original_read, original_mark = RepairQuery.read, _ViewBase._mark

                async def held_read(self: Any, keys: Any = None) -> Any:
                    rows = await original_read(self, keys)
                    reads.append(None if keys is None else tuple(keys))
                    if keys is None and len(reads) == 1:
                        scanned.set()
                        await proceed.wait()
                    return rows

                def mark(self: Any, event: Any) -> None:
                    original_mark(self, event)
                    if "absent-355" in self._dirty.values():
                        deleted.set()

                with monkeypatch.context() as patch:
                    patch.setattr(RepairQuery, "read", held_read)
                    patch.setattr(_ViewBase, "_mark", mark)
                    opening = asyncio.create_task(
                        cache.extracted_view(Filters.always(), Extractors.identity())
                        if extracted
                        else cache.key_view(Filters.always())
                    )
                    try:
                        async with asyncio.timeout(20):
                            await scanned.wait()
                            await other.remove("absent-355")
                            await deleted.wait()
                            assert not opening.done()
                            proceed.set()
                            view = await opening
                        try:
                            assert await view.contains_key("nullable")
                            if await view.contains_key("absent-355"):
                                failures.append(("repair", extracted, reads))
                            assert reads == [None, ("absent-355",)], reads
                            if extracted:
                                assert await view.get("nullable") is None
                        finally:
                            await view.close()
                    finally:
                        proceed.set()
                        if not opening.done():
                            opening.cancel()
                            await asyncio.gather(opening, return_exceptions=True)
                print(f"Restricted membership repair extracted={extracted} reads={reads}")
    assert peer.returncode == 0
    assert not failures, failures
    print(f"Verified restricted membership {jar.name}, mapped null, absent key and both repairs, Java exit 0")
