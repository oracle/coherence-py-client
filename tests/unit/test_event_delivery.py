# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.
"""One incoming notification, independent registrations and callback data."""

import asyncio
from dataclasses import dataclass
from typing import Any, AsyncIterator

import pytest
import pytest_asyncio

from coherence.cache_service_messages_v1_pb2 import MapEventMessage
from coherence.event import MapListener
from coherence.messages_pb2 import MapEventResponse
from coherence.pof import PofContext
from coherence.serialization import JSONSerializer, PofSerializer, proxy
from tests.unit.test_subscriptions import Wire


@proxy("test.delivery.Key")
@dataclass(unsafe_hash=True)
class Key:
    number: int


@pytest_asyncio.fixture(params=[(v, s) for v in (0, 1) for s in ("json", "pof")])
async def wire(request: pytest.FixtureRequest) -> AsyncIterator[Wire]:
    version, fmt = request.param
    context = PofContext().register(
        12345, Key, read=lambda r: Key(r.read_int32(0)), write=lambda w, k: w.write_int32(0, k.number)
    )
    w = Wire(version, JSONSerializer() if fmt == "json" else PofSerializer(context))
    try:
        if not version:
            await w.change(w.manager._ensure_stream())
        yield w
        w.check_idle()
    finally:
        await w.close()


async def settle(w: Wire) -> None:
    for _ in range(100):
        if w.inbox.empty() and w.manager._worker is None:
            return
        await asyncio.sleep(0)
    raise AssertionError("callbacks did not drain")


@pytest.mark.asyncio
async def test_union_removal_consecutive_and_transformed(wire: Wire) -> None:
    w = wire
    m = w.manager
    seen: list[Any] = []
    listener = MapListener().on_any(lambda e: seen.append(("same", e.key)))
    other = MapListener().on_any(lambda e: seen.append(("other", e.key)))
    await w.change(m._register_key_listener(listener, "a"))
    req = await w.change(m._register_filter_listener(listener, None))
    await m._register_filter_listener(other, None)
    for _ in range(2):
        await w.event(req.filterId, req.filterId)
    await settle(w)
    assert seen == [("same", "a"), ("other", "a")] * 2
    await w.change(m._remove_key_listener(listener, "a"))
    seen.clear()
    await w.event(req.filterId)
    await settle(w)
    assert seen == [("same", "a"), ("other", "a")]
    await m._remove_filter_listener(listener, None)
    await w.change(m._register_key_listener(listener, "a"))
    seen.clear()
    event = MapEventMessage if w.version else MapEventResponse
    w.push(
        event(
            id=1, key=w.serializer.serialize_key("a"), filterIds=[req.filterId], transformationState=event.TRANSFORMED
        )
    )
    await settle(w)
    assert seen == [("other", "a")]
    await w.change(m._remove_key_listener(listener, "a"))
    await w.change(m._remove_filter_listener(other, None))


@pytest.mark.asyncio
async def test_callbacks_decode_independent_keys_and_values(wire: Wire) -> None:
    w = wire
    m = w.manager
    seen: list[Any] = []

    def mutate(e: Any) -> None:
        seen.append(("mutator", e.key.number))
        e.key.number = 99
        e.new.append("changed")

    def observe(e: Any) -> None:
        seen.append(("observer", e.key.number, list(e.new)))

    owner = MapListener().on_any(mutate).on_any(observe)
    peer = MapListener().on_any(observe)
    req = await w.change(m._register_filter_listener(owner, None))
    await w.change(m._register_key_listener(peer, Key(7)))
    event = MapEventMessage if w.version else MapEventResponse
    for _ in range(2):
        w.push(
            event(
                id=1,
                key=w.serializer.serialize_key(Key(7)),
                filterIds=[req.filterId],
                newValue=w.serializer.serialize(["original"]),
            )
        )
    await settle(w)
    assert seen == [("mutator", 7), ("observer", 7, ["original"]), ("observer", 7, ["original"])] * 2
    await w.change(m._remove_key_listener(peer, Key(7)))
    await w.change(m._remove_filter_listener(owner, None))
