# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Exercise the Python client on split, balanced and rebalancing clusters using the pinned S2 mappings."""

import argparse
import asyncio
import hashlib
import importlib.util
import json
import os
import subprocess
import tempfile
from pathlib import Path
from typing import Any
from unittest.mock import patch
from uuid import uuid4
from xml.etree import ElementTree as ET

from coherence import Aggregators, Extractors, Filters, Options, Processors, ReadResult, Session, Transport
from coherence import _pof as pof
from coherence.comparator import SafeComparator
from coherence.event import MapEvent, MapListener
from coherence.filter import LikeFilter, MapEventFilter
from coherence.serialization import proxy
from tests import pof_evolution, pof_frames, pof_hierarchy, pof_map_deltas, pof_nested_edits, pof_opaque
from tests.aggregate_final import aggregate_final
from tests.aggregate_results import aggregate_results
from tests.aggregation_controls import aggregation_controls
from tests.association import associated_queries, partition_queries, register_routes, routed_keys
from tests.balanced_indexes import balanced_indexes, ownership, wait_for_balance
from tests.bean_paths import bean_paths
from tests.bulk_freeze import bulk_freeze
from tests.bulk_targets import bulk_targets
from tests.cache_views import cache_views
from tests.capability_compatibility import capability_compatibility
from tests.comparator_controls import comparator_controls, has_sorted_results
from tests.composite_results import composite_results
from tests.conditional_expiry import conditional_expiry
from tests.conditional_guards import conditional_guards
from tests.conformance import matrix
from tests.conformance.overlap import overlap
from tests.continuous import continuous
from tests.control_lists import control_lists
from tests.control_roles import control_roles
from tests.empty_selection import empty_selection
from tests.encoded_near import encoded_near
from tests.event_metadata import event_metadata
from tests.event_origins import event_origins
from tests.event_projection import event_projection
from tests.extend_controls import extend_controls
from tests.extracted_views import extracted_views
from tests.filtered_pages import filtered_pages, has_numbered_pages
from tests.final_operands import final_operands
from tests.index_transfer import run_transfers
from tests.json_keys import check_json_keys
from tests.json_primitives import json_primitives, numeric_support
from tests.key_views import key_views
from tests.listener_delivery import listener_delivery
from tests.local_paths import local_paths
from tests.local_view_queries import local_view_queries
from tests.mutation_fences import mutation_fences
from tests.near_fills import near_fills
from tests.near_invalidation import java_writer, near_invalidation
from tests.near_lifecycle import near_lifecycle
from tests.near_present import near_present
from tests.near_readers import listener_free, near_readers
from tests.near_refresh import near_refresh
from tests.nested_numeric import nested_arithmetic
from tests.numeric_aggregates import comparator_extrema, decimal_aggregates, historical_double_max, numeric_aggregates
from tests.ordered_pages import has_ordered_pages, ordered_pages
from tests.ordered_query import ordered_query
from tests.path_controls import path_controls
from tests.pof_arrays import array_controls
from tests.pof_controls import verify_controls
from tests.pof_listeners import view_events
from tests.pof_tagged import tagged_controls
from tests.pof_temporal import temporal_controls
from tests.pof_types import Key, NewAccount, boxed_key_context, new_context, register_key
from tests.pof_uniform import edited_accounts, uniform_controls
from tests.priming_owners import priming_owners
from tests.processor_branches import processor_branches
from tests.processor_controls import processor_controls, register_item
from tests.projected_views import projected_views
from tests.query_close import query_close
from tests.query_controls import query_filters
from tests.query_membership import query_membership
from tests.query_options import query_options
from tests.read_bundles import read_bundles
from tests.readiness import readiness
from tests.reconcile import reconcile_rows
from tests.repair_queries import pof_repair_keys, repair_queries
from tests.required_extractors import required_extractors
from tests.unit.pof_manifest import load_manifest
from tests.vector_controls import vector_controls
from tests.verified_expiry import verified_expiry
from tests.versioned_controls import versioned_controls
from tests.view_changes import view_changes
from tests.view_indexes import view_indexes
from tests.view_mutations import view_mutations
from tests.view_outcomes import view_outcomes
from tests.view_predicates import view_predicates
from tests.view_recovery import periodic_and_session_close, view_recovery
from tests.view_selection import view_selection
from tests.view_source import view_source
from tests.writable_views import writable_views
from tests.write_bundles import write_bundles


def account(balance: int) -> NewAccount:
    return NewAccount("EUR", balance, "Ada")


async def operation(session: Session, name: str, op: str) -> str:
    cache = await session.get_cache(name)
    frames: list[str] = []
    serializer = session._serializer
    encode = serializer.serialize
    decode = serializer.deserialize

    def send(value: object) -> bytes:
        data = encode(value)
        frames.append("sent " + data.hex())
        return data

    def receive(data: bytes) -> Any:
        frames.append("received " + data.hex())
        return decode(data)

    with patch.object(serializer, "serialize", send), patch.object(serializer, "deserialize", receive):
        if op == "put":
            assert await cache.put("a", account(42)) is None
        elif op == "overwrite":
            assert await cache.put("a", account(43)) == account(42)
        elif op == "get":
            assert await cache.get("a") == account(43)
        elif op == "putall":
            await cache.put_all({"a": account(42), "b": account(43)})
        elif op == "getall":
            entries = [(e.key, e.value) async for e in await cache.get_all({"a", "b", "missing"})]
            assert len(entries) == 2 and dict(entries) == {"a": account(42), "b": account(43)}
        else:
            raise ValueError(op)
    return "\n".join(frames)


def typed_keys() -> dict[str, object]:
    return {"integer": pof.Int32(1), "long": pof.Int64(1), "boolean": True, "key": Key(2**53 + 1, "west")}


async def key_identity(session: Session, port: str, version: int) -> None:
    """Store an explicit boxed Long, then try to reuse it with a primitive binding."""
    options = Options(address=f"127.0.0.1:{port}", ser_format="pof", pof_context=boxed_key_context())
    peer = await Session.create(options) if version else Session(options)
    try:
        name = "pof-" + uuid4().hex
        boxed, primitive = await peer.get_cache(name), await session.get_cache(name)
        key = Key(1, "west")
        await boxed.put(key, "one")
        assert [k async for k in await boxed.keys()] == [key]
        try:
            async for _ in await primitive.keys():
                raise AssertionError("A different binary key escaped the query")
        except pof.PofError as error:
            assert "non-reproducible" in str(error)
        else:
            raise AssertionError("The key mismatch was silently dropped")
        assert await boxed.remove(key) == "one"
        shared = Key(42, "west")
        await boxed.put(shared, "answer")
        assert [k async for k in await primitive.keys()] == [shared]
        assert await primitive.remove(shared) == "answer"
        print(f"verified v{version} boxed and primitive POF key identity")
    finally:
        await peer.close()


async def exchange(session: Session, storage: Any, proxy_member: Any) -> None:
    name = "pof-" + uuid4().hex
    cache = await session.get_cache(name)
    keys = typed_keys()

    def java(kind: str, previous: str, put: str) -> None:
        frame = storage.request(f"exchange {name} {kind} {previous} {put}", "KEY")
        assert frame == session._serializer.serialize_key(keys[kind]).hex(), (kind, frame)

    members = (proxy_member, storage)

    async def measured(kind: str, op: str, balance: int | None) -> None:
        # Keep Java application reads and writes outside the interval.
        for member in members:
            member.request("reset", "OK")
        key = keys[kind]
        if op == "miss":
            assert await cache.get_or_default(key, "missing") == "missing"
        elif op == "get":
            assert await cache.get(key) == account(42)
        else:
            assert await cache.put(key, account(43)) == account(42)
        hooks = {m.role: m.counts() for m in members}
        stored = storage.request(f"inspect {name} {kind} - -", "VALUE")
        assert storage.counts() == hooks["storage"]
        assert all(not any(counts.values()) for counts in hooks.values()), hooks
        expected = "-" if balance is None else session._serializer.serialize(account(balance)).hex()
        assert stored == expected, (kind, op, stored, expected)
        print(
            json.dumps(
                dict(protocol=session._protocol_version, keyType=kind, operation=op, hooks=hooks, logicalBytes=stored)
            )
        )

    for kind, key in keys.items():
        await measured(kind, "miss", None)
        java(kind, "-", "42")
        await measured(kind, "get", 42)
        await measured(kind, "overwrite", 43)
        java(kind, "43", "42")
        assert await cache.put_if_absent(key, account(43)) == account(42)
        assert not await cache.replace_mapping(key, account(43), account(42))
        assert await cache.replace_mapping(key, account(42), account(43))
        java(kind, "43", "-")
        assert not await cache.remove_mapping(key, account(42))
        assert await cache.replace(key, account(42)) == account(43)

    assert await cache.size() == len(keys)
    values = {key: account(42 + i) for i, key in enumerate(keys.values())}
    await cache.put_all(values)
    rows = [(e.key, e.value) async for e in await cache.get_all({*values, "missing"})]
    assert len(rows) == len(values) and dict(rows) == values
    for pages in (False, True):
        rows = [(e.key, e.value) async for e in await cache.entries(by_page=pages)]
        assert len(rows) == len(values) and dict(rows) == values
        result = [k async for k in await cache.keys(by_page=pages)]
        assert len(result) == len(values) and set(result) == set(values)
        assert sorted([v.balance async for v in await cache.values(by_page=pages)]) == [42, 43, 44, 45]
    for kind, key in keys.items():
        java(kind, str(values[key].balance), "-")
        assert await cache.remove_mapping(key, values[key])
        assert await cache.remove(key) is None
        java(kind, "-", "-")
    assert await cache.put("null", None) is None
    assert await cache.contains_key("null")
    assert await cache.get_or_default("null", "missing") is None
    assert session.transport is Transport.GRPC
    assert session.capabilities.grpc_cache_version == session._protocol_version
    assert session.capabilities.supports("lookup")
    assert await cache.lookup("null") == ReadResult(True, None)
    assert await cache.lookup("missing") == ReadResult(False, None)
    print(f"verified gRPC lookup presence and capabilities on v{session._protocol_version}")
    print(f"verified typed Java/Python exchange, conditions, partial bulk and pages on v{session._protocol_version}")


async def key_events(session: Session, storage: Any, proxy_member: Any) -> None:
    """Measure listener registration and event payloads outside the S2 CRUD intervals."""
    name = "pof-" + uuid4().hex
    cache = await session.get_cache(name)
    members = (proxy_member, storage)
    serializer = session._serializer
    events: asyncio.Queue[tuple[str, MapEvent[Any, Any]]] = asyncio.Queue()

    def listener(label: str) -> MapListener[Any, Any]:
        return MapListener().on_any(lambda e: events.put_nowait((label, e)))

    def reset() -> None:
        for member in members:
            member.request("reset", "OK")

    def report(operation: str, **frames: str) -> None:
        hooks = {m.role: m.counts() for m in members}
        print(json.dumps(dict(protocol=session._protocol_version, operation=operation, hooks=hooks, **frames)))

    for kind, key in typed_keys().items():
        # Multiple local consumers share a registration. Remove with a fresh
        # equivalent key, retaining full delivery for the remaining consumer.
        first, second = listener("first"), listener("second")
        reset()
        await cache.add_map_listener(first, key)
        await cache.add_map_listener(second, key, lite=True)
        report("subscribe", keyType=kind)
        frame = storage.request(f"exchange {name} {kind} - 42", "KEY")
        assert frame == serializer.serialize_key(key).hex()
        received = set()
        for _ in range(2):
            label, event = await asyncio.wait_for(events.get(), 5)
            received.add(label)
            assert event.description == "insert" and event._key_bytes.hex() == frame
            assert type(event.key) is type(key) and event.key == key
            assert event.old is None and event.new == account(42)
        assert received == {"first", "second"}
        reset()
        await cache.remove_map_listener(second, typed_keys()[kind])
        report("remove-shared", keyType=kind)

        # A same-key update bounds the negative assertion for the removed
        # consumer. The Java application write above is outside this interval.
        reset()
        assert await cache.put(key, account(43)) == account(42)
        label, event = await asyncio.wait_for(events.get(), 5)
        assert label == "first" and event.description == "update"
        assert type(event.key) is type(key) and event.key == key
        assert event.old == account(42) and event.new == account(43)
        assert event._key_bytes.hex() == frame
        assert event._old_value_bytes == serializer.serialize(account(42))
        assert event._new_value_bytes == serializer.serialize(account(43))
        report(
            "update-with-event",
            keyType=kind,
            key=frame,
            old=event._old_value_bytes.hex(),
            new=event._new_value_bytes.hex(),
        )
        reset()
        await cache.remove_map_listener(first, typed_keys()[kind])
        report("unsubscribe", keyType=kind)
        assert events.empty()

        # Measure the same overwrite with no subscription and with a
        # standalone lite subscriber, using the same cache, key and values.
        await cache.put(key, account(42))
        reset()
        assert await cache.put(key, account(43)) == account(42)
        report("update-unsubscribed", keyType=kind, key=frame)
        await cache.put(key, account(42))
        reset()
        await cache.add_map_listener(second, key, lite=True)
        report("subscribe-lite", keyType=kind)
        reset()
        assert await cache.put(key, account(43)) == account(42)
        label, event = await asyncio.wait_for(events.get(), 5)
        assert label == "second" and event.description == "update"
        assert type(event.key) is type(key) and event.key == key
        assert event._key_bytes.hex() == frame
        # Lite is a hint. Validate any values supplied and log the actual frames.
        assert event.old in (None, account(42)) and event.new in (None, account(43))
        report(
            "update-lite",
            keyType=kind,
            key=frame,
            old=event._old_value_bytes.hex(),
            new=event._new_value_bytes.hex(),
        )
        reset()
        await cache.remove_map_listener(second, typed_keys()[kind])
        report("unsubscribe-lite", keyType=kind)
        assert events.empty()

        # Unlike key subscriptions, filtered delivery may require server-side
        # predicate evaluation. Measure it outside the CRUD and key intervals.
        above = Filters.greater("balance", pof.Int64(41))
        remove: MapEventFilter[Any, Any] = MapEventFilter(0x14, above)
        upsert: MapEventFilter[Any, Any] = MapEventFilter(0x29, above)
        assert await cache.put(key, account(42)) == account(43)
        reset()
        await cache.add_map_listener(second, remove, lite=True)
        await cache.add_map_listener(first, upsert)
        report("subscribe-filters", keyType=kind)
        reset()
        assert await cache.put(key, account(43)) == account(42)
        label, event = await asyncio.wait_for(events.get(), 5)
        assert (label, event.description, event.key) == ("first", "update", key)
        assert event._key_bytes.hex() == frame and type(event.key) is type(key)
        assert event.old == account(42) and event.new == account(43)
        assert event._old_value_bytes == serializer.serialize(account(42))
        assert event._new_value_bytes == serializer.serialize(account(43))
        report(
            "update-filter-full",
            keyType=kind,
            key=frame,
            old=event._old_value_bytes.hex(),
            new=event._new_value_bytes.hex(),
        )
        reset()
        await cache.remove_map_listener(first, upsert)
        report("unsubscribe-filter-full", keyType=kind)
        reset()
        assert await cache.put(key, account(41)) == account(43)
        label, event = await asyncio.wait_for(events.get(), 5)
        assert (label, event.description, event.key) == ("second", "update", key)
        assert event._key_bytes.hex() == frame and type(event.key) is type(key)
        assert event.old in (None, account(43)) and event.new in (None, account(41))
        report(
            "update-filter-lite",
            keyType=kind,
            key=frame,
            old=event._old_value_bytes.hex(),
            new=event._new_value_bytes.hex(),
        )
        reset()
        await cache.remove_map_listener(second, remove)
        report("unsubscribe-filter-lite", keyType=kind)
        assert events.empty()
    print(f"verified typed key and filter listener payloads on v{session._protocol_version}")


async def migration(native: Session, legacy: Session) -> None:
    """Exercise a serializer rollout on a fresh POF-backed cache with a stable string key."""
    assert native.scope == legacy.scope and native.format == "pof" and legacy.format == "json"
    name = f"pof-{uuid4().hex}"
    old = await legacy.get_cache(name)
    new = await native.get_cache(name)
    assert await new.is_ready() and await new.is_empty()
    assert await old.put("a", account(42)) is None
    assert await new.get("a") == account(42)
    assert await new.contains_value(account(42))
    assert await new.put("a", account(43)) == account(42)
    assert await old.get("a") == account(43)
    assert await new.size() == 1
    assert await new.remove("a") == account(43)
    assert not await old.contains_key("a")
    print(f"verified JSON and typed POF migration on v{native._protocol_version}")


async def between_controls(session: Session, service: str) -> None:
    cache = await session.get_cache(f"{service}-{uuid4().hex}")
    try:
        number = pof.Int32 if session.format == "pof" else int
        await cache.put_all({str(i): number(i) for i in range(5)})
        identity, low, high = Extractors.identity(), number(1), number(3)
        for predicate, expected in [
            (Filters.between(identity, low, high), ["1", "2", "3"]),
            (Filters.between(identity, low, high, False, False), ["2"]),
            (Filters.between(identity, low, high, False), ["2", "3"]),
            (Filters.between(identity, low, high, include_upper_bound=False), ["1", "2"]),
            (Filters.between(identity, low, low), ["1"]),
        ]:
            assert sorted([k async for k in await cache.keys(predicate)]) == expected
    finally:
        await cache.release()


async def like_controls(session: Session, service: str) -> None:
    cache = await session.get_cache(f"{service}-{uuid4().hex}")
    try:
        identity = Extractors.identity()
        values = ["0", "012", "0A", "0a", "0%", "0_", "%", "_", "A_0", "a%1", "Abc"]
        await cache.put_all({v: v for v in values})
        for predicate, expected in [
            (Filters.like(identity, "0%"), values[:6]),
            (LikeFilter(identity, "0_"), ["0A", "0a", "0%", "0_"]),
            (Filters.like(identity, "0%", escape="0"), ["%"]),
            (LikeFilter(identity, "0_", escape_char="0"), ["_"]),
            (Filters.like(identity, "0a"), ["0a"]),
            (Filters.like(identity, "0a", ignore_case=True), ["0a", "0A"]),
            (Filters.like(identity, "a!_%", "!", True), ["A_0"]),
            (Filters.like(identity, "a£%%", "£"), ["a%1"]),
        ]:
            actual = [k async for k in await cache.keys(predicate)]
            assert sorted(actual) == sorted(expected), (predicate, actual, expected)
        print(f"verified v{session._protocol_version} {session.format} LIKE escapes on {service}")
    finally:
        await cache.release()


async def membership(session: Session, service: str) -> None:
    cache = await session.get_cache(f"{service}-{uuid4().hex}")
    try:
        assert not await cache.contains_entry("missing", None)
        await cache.put("null", None)
        assert await cache.contains_entry("null", None)
        assert not await cache.contains_entry("null", False)
        await cache.put("flag", False)
        assert await cache.contains_entry("flag", False)
        assert not await cache.contains_entry("flag", True)
        if session.format == "pof":
            await cache.put(pof.Int32(1), pof.Int64(1))
            assert await cache.contains_entry(pof.Int32(1), pof.Int64(1))
            assert not await cache.contains_entry(pof.Int64(1), pof.Int64(1))
            assert not await cache.contains_entry(pof.Int32(1), pof.Int32(1))
            await cache.put("a", account(42))
            assert await cache.contains_entry("a", account(42))
            assert not await cache.contains_entry("a", account(43))
    finally:
        await cache.release()


async def query_controls(session: Session, service: str) -> None:
    cache = await session.get_cache(f"{service}-{uuid4().hex}")
    identity = Extractors.identity()
    predicate = Filters.greater(identity, pof.Int32(10))
    bounded = Filters.all([predicate, Filters.less(identity, pof.Int32(20))])
    order = SafeComparator()
    values = {"a": pof.Int32(18), "b": pof.Int32(7), "c": pof.Int32(12), "d": pof.Int32(25)}
    await cache.put_all(values)
    await cache.add_index(identity, ordered=True, comparator=order)
    try:
        # On v1 the matching-format binary proxy can return unordered rows.
        # Exercise both wire requests on each service and assert order on the object path.
        result = [v async for v in await cache.values(bounded, order)]
        rows = [(e.key, e.value) async for e in await cache.entries(bounded, order)]
        assert len(result) == len(rows) == 2
        assert set(result) == {values["a"], values["c"]}
        assert dict(rows) == {"a": values["a"], "c": values["c"]}
        if service == "java" or not session._protocol_version:
            assert result == [values["c"], values["a"]]
            assert rows == [("c", values["c"]), ("a", values["a"])]
        assert await cache.aggregate(Aggregators.count(), filter=bounded) == pof.Int32(2)
        assert await cache.invoke("a", Processors.extract()) == values["a"]
        restricted = Filters.for_keys(bounded, ["a", "b", "absent"])
        assert [(e.key, e.value) async for e in await cache.entries(restricted)] == [("a", values["a"])]
        assert [k async for k in await cache.keys(Filters.for_keys(predicate, []))] == []
        selected = Filters.equals(identity, values["c"])
        assert [k async for k in await cache.keys(selected)] == ["c"]
    finally:
        await cache.remove_index(identity)

    await cache.clear()
    await cache.put_all({"a": account(43), "b": account(42)})
    balance = Extractors.extract("balance")
    assert await cache.invoke("a", Processors.extract(balance)) == pof.Int64(43)
    rich = Filters.greater(balance, pof.Int64(41))
    if service == "java" and session._protocol_version == 1:
        order = SafeComparator("balance")
        assert [v async for v in await cache.values(rich, order)] == [account(42), account(43)]
    results = await cache.invoke_all(Processors.extract(balance), filter=rich)
    assert {e.key: e.value async for e in results} == {"a": pof.Int64(43), "b": pof.Int64(42)}
    print(f"verified query and index controls, invoke and count on v{session._protocol_version} {service}")


async def listener_controls(session: Session, service: str) -> None:
    cache = await session.get_cache(f"{service}-{uuid4().hex}")
    events: asyncio.Queue[tuple[str, MapEvent[Any, Any]]] = asyncio.Queue()
    public = MapListener().on_any(lambda e: events.put_nowait(("default", e)))
    key = MapListener().on_any(lambda e: events.put_nowait(("key", e)))
    filtered = MapListener().on_any(lambda e: events.put_nowait(("filter", e)))
    await cache.add_map_listener(public)
    await cache.add_map_listener(key, "a")
    await cache.add_map_listener(filtered, Filters.greater(Extractors.identity(), pof.Int32(10)))
    await cache.put("a", pof.Int32(11))
    labels = []
    for _ in range(3):
        label, event = await asyncio.wait_for(events.get(), 5)
        assert event.key == "a" and event.old is None and event.new == pof.Int32(11)
        labels.append(label)
    assert sorted(labels) == ["default", "filter", "key"]
    await cache.remove_map_listener(filtered, Filters.greater(Extractors.identity(), pof.Int32(10)))
    await cache.remove_map_listener(public)
    await cache.put("a", pof.Int32(12))
    label, event = await asyncio.wait_for(events.get(), 5)
    assert label == "key" and event.old == pof.Int32(11) and event.new == pof.Int32(12)
    await cache.remove_map_listener(key, "a")
    assert events.empty()
    print(f"verified default, key and filtered listeners on v{session._protocol_version} {service}")


async def subscription_recovery(session: Session, writer: Session, service: str) -> None:
    name = f"{service}-{uuid4().hex}"
    cache: Any = await session.get_cache(name)
    peer = await writer.get_cache(name)
    manager = cache._events_manager
    seen: asyncio.Queue[tuple[str, str]] = asyncio.Queue()

    async def read_back(event: MapEvent[str, str]) -> None:
        seen.put_nowait(("key", await cache.get(event.key)))

    key = MapListener(synchronous=True).on_any(read_back)
    filtered = MapListener().on_any(lambda e: seen.put_nowait(("filter", e.new)))
    await cache.add_map_listener(key, "a", lite=True)
    await cache.add_map_listener(filtered)
    async with asyncio.timeout(20):
        for index in range(4):
            if index:
                generation = manager._generation
                stream = cache._stream_handler._stream if session._protocol_version else manager._event_stream
                stream.cancel()  # Leave both channels and the independent writer connected.
                while manager._generation == generation:
                    await asyncio.sleep(0.01)
                await manager._wait_ready()
            value = f"round-{index}"
            await peer.put("a", value)
            assert sorted([await seen.get(), await seen.get()]) == [("filter", value), ("key", value)]
        await cache.remove_map_listener(key, "a")
        await peer.put("a", "marker")
        assert await seen.get() == ("filter", "marker")
        await cache.remove_map_listener(filtered)
    await cache.release()
    assert seen.empty() and not manager._callbacks and not manager._recovery
    print(f"verified recovery on v{session._protocol_version} {session.format} to {service}")


async def connect(port: str, version: int, wire: str) -> Session:
    context = new_context() if wire == "pof" else None
    if context is not None:
        register_key(context)
        register_item(context)
        register_routes(context)
    options = Options(address=f"127.0.0.1:{port}", ser_format=wire, pof_context=context)
    assert options.address == f"127.0.0.1:{port}"
    session = await Session.create(options) if version else Session(options)
    assert session._protocol_version == version and session.format == wire
    return session


def run(fixtures: Path, classpath: Path, transfer_only: bool, strict_index: bool) -> None:
    if not __debug__:
        raise RuntimeError("The S2 interoperability checks require Python assertions")
    assert load_manifest(fixtures / "pof/manifest.json") == load_manifest()
    deps = classpath.read_text().strip()
    # The v0 transport has no negotiation response with a server version.
    (core_path,) = [
        Path(path)
        for path in deps.split(os.pathsep)
        if Path(path).name.startswith("coherence-") and Path(path).name[len("coherence-") :][:1].isdigit()
    ]
    core = core_path.name
    core_digest = hashlib.sha256(core_path.read_bytes()).hexdigest()
    old_max = historical_double_max(core_path)
    numeric_aliases, old_minimum = numeric_support(core_path)
    sorted_results = has_sorted_results(deps)
    numbered_pages = has_numbered_pages(deps)
    forward_pages = has_ordered_pages(deps)
    # The 14.1.2 core has no AI classes or POF registrations.
    vectors_available = not core.startswith("coherence-14.1.2")
    spec = importlib.util.spec_from_file_location("s2", fixtures / "live/run.py")
    assert spec and spec.loader
    s2: Any = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(s2)
    proxy("account")(NewAccount)
    with tempfile.TemporaryDirectory() as temp, asyncio.Runner() as runner:
        member = Path("tests/fixtures/pof/IndexMember.java")
        if transfer_only:
            cp = s2.compile_fixture(deps, temp, [member])
            run_transfers(s2, cp, core_path, runner, connect, strict_index)
            return
        extra = [
            s2.MAIN / "java/grpc/client/interop/PortableFixtures.java",
            *(
                s2.MAIN / f"java/grpc/client/interop/recovery/{source}.java"
                for source in ("InteropBarriers", "InteropReferenceCache", "RecoveryCommands")
            ),
            Path("tests/fixtures/pof/TypedMember.java"),
            Path("tests/fixtures/pof/NestedReadback.java"),
            member,
            *(
                src
                for src in sorted(Path("tests/fixtures/pof").glob("*Fixtures.java"))
                if vectors_available or src.stem != "VectorFixtures"
            ),
        ]
        cp = s2.compile_fixture(deps, temp, extra)
        subprocess.run(
            ["java", "-cp", cp, "grpc.client.interop.HierarchyFixtures", *pof_hierarchy.edits()], check=True, timeout=60
        )
        print("verified three inherited POF edits with Java")
        edited = [pof_evolution.edit_account(suffix).hex() for suffix in pof_evolution.SUFFIXES]
        subprocess.run(["java", "-cp", cp, "grpc.client.interop.EvolutionFixtures", *edited], check=True, timeout=60)
        edits = [pof_evolution.edit_future_record(record).hex() for record in pof_evolution.future_records().values()]
        subprocess.run(["java", "-cp", cp, "grpc.client.interop.FutureFixtures", *edits], check=True, timeout=60)
        subprocess.run(
            ["java", "-cp", cp, "grpc.client.interop.UniformFixtures", *edited_accounts()], check=True, timeout=60
        )
        subprocess.run(
            ["java", "-cp", cp, "grpc.client.interop.OpaqueFixtures", *pof_opaque.edits()], check=True, timeout=60
        )
        print("verified 10 opaque POF edits with Java")
        subprocess.run(
            ["java", "-cp", cp, "grpc.client.interop.NestedReadback", *pof_nested_edits.edits()], check=True, timeout=60
        )
        print("verified nested POF edit and restoration with Java")
        subprocess.run(
            ["java", "-cp", cp, "grpc.client.interop.MapDeltaFixtures", *pof_map_deltas.deltas()],
            check=True,
            timeout=60,
        )
        print("verified POF map edits and binary deltas with Java")
        print("verified local POF property edits with Java for evolution, future fields, uniform values and hierarchy")
        verify_controls(
            subprocess.check_output(["java", "-cp", cp, "grpc.client.interop.ControlFixtures"], text=True, timeout=60)
        )
        vectors_dir = Path("tests/fixtures/pof")
        for vectors in sorted([*vectors_dir.glob("*Fixtures.hex"), *vectors_dir.glob("*Fixtures.tsv")]):
            if not vectors_available and vectors.stem == "VectorFixtures":
                continue
            output = subprocess.check_output(
                ["java", "-cp", cp, f"grpc.client.interop.{vectors.stem}"], text=True, timeout=60
            )
            assert output.splitlines() == vectors.read_text().splitlines(), vectors.name
            print(f"verified {len(output.splitlines())} Java vectors for {vectors.stem}")
        # Add S1's CompositeKey to the temporary S2 mapping. Retain the instrumented Account.
        config = Path(temp) / "grpc/client/interop/conversion/pof-config.xml"
        mapping = ET.parse(config)
        types = mapping.find("{*}user-type-list")
        key_type = ET.parse(s2.MAIN / "resources/grpc/client/interop/pof-config-v2.xml").find(
            ".//{*}user-type[{*}type-id='10001']"
        )
        assert types is not None and key_type is not None
        types.append(key_type)
        for item_type in ET.parse("tests/fixtures/pof/processor-pof-config.xml").findall(".//{*}user-type"):
            types.append(item_type)
        for route in ET.parse("tests/fixtures/pof/association-pof-config.xml").findall(".//{*}user-type"):
            types.append(route)
        ET.register_namespace("", "http://xmlns.oracle.com/coherence/coherence-pof-config")
        ET.register_namespace("xsi", "http://www.w3.org/2001/XMLSchema-instance")
        mapping.write(config, encoding="utf-8")
        with s2.cluster(cp, "grpc.client.interop.TypedMember") as members:
            storage, proxy_member, port = members
            frames = pof_frames.account_frames()
            for version in [0, 1]:
                framed = runner.run(pof_frames.frame_session(port, version))
                try:

                    def forward(name: str, op: str) -> str:
                        return runner.run(pof_frames.operation(framed, name, op, frames))

                    for service in ("pof", "java"):
                        s2.measure(members, "python-encoded", f"v{version}", "pof", service, forward, core)
                        runner.run(pof_frames.controls(framed, service, frames[0]))
                    runner.run(pof_frames.front_and_reconnect(framed, frames[0]))
                    peer = runner.run(pof_frames.frame_session(port, version))
                    try:
                        for service in ("pof", "java"):
                            runner.run(encoded_near(framed, peer, service))
                            runner.run(near_refresh(framed, peer, service))
                    finally:
                        runner.run(peer.close())
                finally:
                    runner.run(framed.close())
                runner.run(pof_hierarchy.exchange_hierarchy(port, version))
                runner.run(pof_opaque.opaque_controls(port, version))
                runner.run(check_json_keys(port, version))
                observer = runner.run(connect(port, version, "json"))
                try:
                    for wire in ("pof", "json"):
                        session = runner.run(connect(port, version, wire))
                        try:
                            for service in ("pof", "java"):
                                runner.run(empty_selection(session, service))
                                runner.run(aggregate_results(session, service))
                                runner.run(aggregate_final(session, service))
                                runner.run(event_origins(session, observer, service))
                                runner.run(numeric_aggregates(session, service, old_max))
                                runner.run(json_primitives(session, service, numeric_aliases, old_minimum))
                                runner.run(decimal_aggregates(session, service))
                                runner.run(comparator_extrema(session, service))
                                runner.run(query_options(session, service, core_digest))
                                runner.run(bulk_targets(session, service))
                                runner.run(extend_controls(session, observer, service))
                        finally:
                            runner.run(session.close())
                finally:
                    runner.run(observer.close())
                for wire in ["pof", "json"]:
                    session = runner.run(connect(port, version, wire))
                    try:

                        def invoke(cache: str, op: str) -> str:
                            return runner.run(operation(session, cache, op))

                        for service in ("pof", "java"):
                            s2.measure(members, "python", f"v{version}", wire, service, invoke, core)
                        if wire == "pof":
                            legacy = runner.run(connect(port, version, "json"))
                            try:
                                runner.run(migration(session, legacy))
                                for service in ("pof", "java"):
                                    for client in (session, legacy):
                                        runner.run(comparator_controls(client, legacy, service, sorted_results))
                            finally:
                                runner.run(legacy.close())
                            runner.run(key_identity(session, port, version))
                            runner.run(pof_repair_keys(port, version))
                            runner.run(exchange(session, storage, proxy_member))
                            runner.run(key_events(session, storage, proxy_member))
                            runner.run(routed_keys(session, storage))
                            runner.run(temporal_controls(session))
                            for service in ("pof", "java"):
                                runner.run(array_controls(session, service))
                                runner.run(tagged_controls(session, service))
                                runner.run(uniform_controls(session, service))
                                runner.run(query_controls(session, service))
                                runner.run(query_filters(session, service, storage))
                                runner.run(listener_controls(session, service))
                                runner.run(aggregation_controls(session, service))
                                runner.run(processor_controls(session, service))
                                if vectors_available:
                                    runner.run(vector_controls(session, service))
                        writer = runner.run(connect(port, version, wire))
                        try:
                            runner.run(java_writer(session, storage))
                            for service in ("pof", "java"):
                                runner.run(processor_branches(session, writer, service))
                                runner.run(control_lists(session, writer, service))
                                runner.run(bulk_freeze(session, writer, service))
                                runner.run(mutation_fences(session, writer, service))
                                runner.run(readiness(session.options, version, service))
                                runner.run(conditional_guards(session, writer, service))
                                runner.run(nested_arithmetic(session, writer, service))
                                runner.run(final_operands(session, writer, service))
                                runner.run(versioned_controls(session, writer, service))
                                runner.run(bean_paths(session, storage, service))
                                runner.run(required_extractors(session, writer, service))
                                runner.run(composite_results(session, writer, service))
                                runner.run(listener_delivery(session, writer, service))
                                runner.run(priming_owners(session, writer, service))
                                runner.run(control_roles(session, writer, service))
                                runner.run(query_membership(session, writer, service))
                                runner.run(reconcile_rows(session, writer, service))
                                runner.run(ordered_query(session, writer, service))
                                runner.run(local_view_queries(session, writer, service))
                                runner.run(local_paths(session, writer, service))
                                runner.run(view_outcomes(session, writer, service))
                                runner.run(query_close(session, service))
                                runner.run(filtered_pages(session, writer, service, numbered_pages))
                                runner.run(ordered_pages(session, writer, service, forward_pages))
                                runner.run(between_controls(session, service))
                                runner.run(like_controls(session, service))
                                runner.run(membership(session, service))
                                runner.run(continuous(session, writer, service, core))
                                runner.run(capability_compatibility(session, writer, service))
                                runner.run(conditional_expiry(session, writer, service, storage))
                                runner.run(verified_expiry(session, writer, service, storage, proxy_member, port))
                                runner.run(path_controls(session, service, storage))
                                runner.run(near_invalidation(session, writer, service))
                                runner.run(near_present(session, writer, service))
                                runner.run(near_readers(session, writer, service))
                                runner.run(listener_free(session, writer, service))
                                runner.run(read_bundles(session, writer, service))
                                runner.run(write_bundles(session, writer, service, core_path))
                                runner.run(subscription_recovery(session, writer, service))
                                runner.run(associated_queries(session, storage, service))
                                runner.run(partition_queries(session, storage, service))
                                runner.run(event_metadata(session, writer, service))
                                runner.run(event_projection(session, writer, service))
                                runner.run(repair_queries(session, writer, service))
                                runner.run(cache_views(session, writer, service))
                                runner.run(key_views(session, writer, service))
                                runner.run(projected_views(session, writer, service))
                                runner.run(extracted_views(session, writer, service))
                                runner.run(view_changes(session, writer, service))
                                runner.run(view_indexes(session, writer, service))
                                runner.run(view_selection(session, writer, service))
                                runner.run(view_source(session, writer, service))
                                runner.run(view_mutations(session, writer, service))
                                runner.run(writable_views(session, writer, service))
                                runner.run(view_predicates(session, writer, service))
                                for near in (False, True):
                                    runner.run(overlap(session, writer, service, near, core))
                                runner.run(view_recovery(session, writer, service))
                                if version == 1 and wire == "json":
                                    runner.run(view_recovery(session, writer, service, near=True))
                                    runner.run(near_lifecycle(session, writer, service))
                                    runner.run(near_fills(session, writer, service))
                                if wire == "pof":
                                    runner.run(view_events(session, writer, service))
                            runner.run(periodic_and_session_close(session, writer))
                        finally:
                            runner.run(writer.close())
                    finally:
                        runner.run(session.close())
            runner.run(matrix.run(storage, port, core))

        # Keep the split-member conversion measurements independent of this topology.
        with s2.cluster(cp, "grpc.client.interop.IndexMember") as (first, second, port):
            owners = (first, second)
            initial = wait_for_balance(owners)
            print("verified 257 balanced primaries and distinct backups for both POF and Java storage")
            for version in (0, 1):
                recorder = runner.run(connect(port, version, "json"))
                try:
                    native = runner.run(connect(port, version, "pof"))
                    try:
                        for service in ("pof", "java"):
                            for client in (recorder, native):
                                runner.run(balanced_indexes(client, recorder, service, owners))
                                assert ownership(owners) == initial, "Partition ownership changed during index checks"
                    finally:
                        runner.run(native.close())
                finally:
                    runner.run(recorder.close())

        run_transfers(s2, cp, core_path, runner, connect, strict_index)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fixtures", type=Path)
    parser.add_argument("classpath", type=Path)
    parser.add_argument("--transfer-only", action="store_true", help="Run only the ordered-index transfer scenarios")
    parser.add_argument("--strict-index", action="store_true", help="Require direct lookups even on known #244 builds")
    run(**vars(parser.parse_args()))
