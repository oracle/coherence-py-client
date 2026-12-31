# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.
"""Every new priming owner has a matching acknowledgement and independent lifetime."""

import asyncio
from typing import Any

import pytest

from coherence import Filters
from coherence.cache_service_messages_v1_pb2 import MapEventMessage
from coherence.event import MapListener
from coherence.messages_pb2 import MapEventResponse
from tests.unit.test_event_delivery import settle
from tests.unit.test_event_delivery import wire as wire_fixture
from tests.unit.test_subscriptions import Wire

wire = wire_fixture


def prime(w: Wire, key: Any = "a") -> None:
    event = MapEventMessage if w.version else MapEventResponse
    w.push(event(id=2 | 8 | 64, key=w.serializer.serialize_key(key), newValue=w.serializer.serialize("prime")))


@pytest.mark.asyncio
async def test_repeat_prime_ack_reject_removal(wire: Wire) -> None:
    w = wire
    m = w.manager
    seen = []
    first = MapListener(priming=True).on_any(lambda e: seen.append(("first", e.priming, e.new)))
    second = MapListener(priming=True).on_any(lambda e: seen.append(("second", e.priming, e.new)))
    pending = asyncio.create_task(m._register_key_listener(first, "a"))
    request = await w.next()
    prime(w)
    await settle(w)
    assert not seen and not pending.done()
    w.respond(request)
    await pending
    await settle(w)
    assert seen == [("first", True, "prime")]
    seen.clear()
    for rejected in (True, False):
        pending = asyncio.create_task(m._register_key_listener(second, "a"))
        request = await w.next()
        assert request.priming and request.lite
        prime(w)
        await settle(w)
        assert not seen
        w.respond(request, fail=rejected)
        if rejected:
            with pytest.raises(Exception, match="rejected"):
                await pending
        else:
            await pending
        await settle(w)
        assert seen == ([] if rejected else [("second", True, "prime")])
    seen.clear()
    await m._remove_key_listener(second, "a")
    await w.event()
    await settle(w)
    assert seen == [("first", False, "value")]
    await w.change(m._remove_key_listener(first, "a"))


class Unhashable(MapListener[Any, Any]):
    __hash__ = None  # type: ignore[assignment]

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Unhashable)


@pytest.mark.asyncio
async def test_owner_identity_and_preflight(wire: Wire) -> None:
    w = wire
    m = w.manager
    seen = []
    a = Unhashable().on_any(lambda _: seen.append("a"))
    b = Unhashable().on_any(lambda _: seen.append("b"))
    await w.change(m._register_key_listener(a, "a"))
    await m._register_key_listener(b, "a")
    await w.event()
    await settle(w)
    assert seen == ["a", "b"]
    await m._remove_key_listener(b, "a")
    seen.clear()
    await w.event()
    await settle(w)
    assert seen == ["a"]
    await w.change(m._remove_key_listener(a, "a"))
    for bad in (object(), None):
        with pytest.raises(TypeError):
            await m._register_key_listener(bad, "a")
    assert not m._key_map
    assert w.writes.empty()


@pytest.mark.asyncio
async def test_key_set_ownership_frozen_targets_and_duplicate_rejection(wire: Wire) -> None:
    w = wire
    m = w.manager
    seen = []
    owner = MapListener(priming=True).on_any(lambda e: seen.append((e.key, e.priming)))
    selector = Filters.for_keys(Filters.always(), ["a", "b"])
    task = asyncio.create_task(m._register_filter_listener(owner, selector))
    for key in ("a", "b"):
        request = await w.next()
        assert w.serializer.deserialize_key(request.key) == key
        prime(w, key)
        w.respond(request)
    await task
    await settle(w)
    assert seen == [("a", True), ("b", True)]
    await w.change(m._register_key_listener(owner, "a"))
    seen.clear()
    await w.event(key_value="a")
    await settle(w)
    assert seen == [("a", False)]
    selector.keys[:] = ["changed"]
    task = asyncio.create_task(m._remove_filter_listener(owner, selector))
    # Removing the overlapping set preserves the direct registration at a.
    request = await w.next()
    assert w.serializer.deserialize_key(request.key) == "b" and not request.subscribe
    w.respond(request)
    await task
    seen.clear()
    await w.event()
    await settle(w)
    assert seen == [("a", False)]
    await w.change(m._remove_key_listener(owner, "a"))
    for predicate in (
        Filters.for_keys(Filters.never(), ["a"]),
        Filters.for_keys(Filters.always(), ["a", "a"]),
        Filters.for_keys(Filters.always(), range(1025)),
    ):
        with pytest.raises(ValueError):
            await m._register_filter_listener(owner, predicate)
    assert not m._key_map and not w.writes.qsize()


@pytest.mark.parametrize("mask", [None, True, 0, -1, 64])
def test_bad_mask(mask: Any) -> None:
    with pytest.raises(ValueError):
        Filters.event(Filters.always(), mask)


def test_listener_options() -> None:
    with pytest.raises(TypeError):
        MapListener(priming=1)
    with pytest.raises(TypeError):
        MapListener(synchronous=None)


@pytest.mark.asyncio
async def test_cancel_discards_provisional_prime(wire: Wire) -> None:
    w = wire
    m = w.manager
    events: list[str] = []
    first = MapListener(priming=True)
    second = MapListener(priming=True).on_any(lambda _: events.append("second"))
    await w.change(m._register_key_listener(first, "a"))
    pending = asyncio.create_task(m._register_key_listener(second, "a"))
    request = await w.next()
    prime(w)
    await settle(w)
    assert not events
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    w.respond(request)
    await asyncio.sleep(0)
    group = m._key_map[w.serializer._key_identity(w.serializer.serialize_key("a"))]
    assert list(group.listeners) == [first]
    assert not events
    m._close()


@pytest.mark.asyncio
async def test_final_mask_rejection_leaves_no_registration(wire: Wire) -> None:
    selector = Filters.event(Filters.always())
    selector.mask = 64
    with pytest.raises(ValueError, match="mask"):
        await wire.manager._register_filter_listener(MapListener(), selector)
    assert not wire.manager._filter_map and wire.writes.empty()


@pytest.mark.asyncio
async def test_first_lite_prime_retains_full_route_and_teardown_kind(wire: Wire) -> None:
    first, normal = MapListener(priming=True), MapListener()
    m = wire.manager
    request = await wire.change(m._register_key_listener(first, "a", lite=True))
    assert request.priming and not request.lite
    await m._register_key_listener(normal, "a")
    await m._remove_key_listener(first, "a")
    assert wire.writes.empty()
    remove = await wire.change(m._remove_key_listener(normal, "a"))
    assert remove.priming and not remove.lite
