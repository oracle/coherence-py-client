# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""JSON identity must survive both user-defined and built-in Python equality."""

import asyncio
from typing import Any, AsyncIterator
from unittest.mock import AsyncMock

import pytest

from coherence import NearCacheOptions
from coherence._near import Mutation, NearCache
from coherence.entry import MapEntry
from coherence.event import MapListener
from coherence.serialization import JSONSerializer
from tests.unit.test_subscriptions import Wire
from tests.unit.test_subscriptions import wire as wire_fixture

wire = wire_fixture
codec = JSONSerializer()


def test_token_identity() -> None:
    identity = codec._key_identity
    assert identity(b'\x15"\\ud83d\\ude00"') == identity('\x15"😀"'.encode())
    assert identity(b'\x15{"id":1,"name":"\\u00e9"}') == identity(codec.serialize_key({"id": 1, "name": "é"}))
    assert identity(b'\x15{"id":1,"x":0}') != identity(b'\x15{"x":0,"id":1}')
    frames = [codec.serialize_key(k) for k in [0, False, 0.0, -0.0, True, 1, 1.0, "1", 2**53, 2**53 + 1]]
    frames.append(b'\x15{"@class":"math.BigInt","value":"1"}')
    assert len(set(map(identity, frames))) == len(frames)
    assert codec.deserialize_key(frames[-1]) == 1


@pytest.mark.parametrize("frame", [b"", b"1", b"\x15-0", b"\x151.00000000000000001", b'\x15{"a":1,"a":2}', b"\x15NaN"])
def test_reject_ambiguous_keys(frame: bytes) -> None:
    with pytest.raises(ValueError):
        codec._key_identity(frame)


@pytest.mark.asyncio
@pytest.mark.parametrize("a,b", [(True, 1), (False, 0), (1, 1.0), (2**53, 2**53 + 1)])
async def test_key_only_routes_and_remove(wire: Wire, a: object, b: object) -> None:
    manager = wire.manager
    seen: asyncio.Queue[str] = asyncio.Queue()
    first = MapListener().on_any(lambda _: seen.put_nowait("a"))
    second = MapListener().on_any(lambda _: seen.put_nowait("b"))
    async with asyncio.timeout(3):
        await wire.change(manager._register_key_listener(first, a))
        await wire.change(manager._register_key_listener(second, b))
        await wire.event(key_value=b)
        assert await seen.get() == "b"
        await wire.change(manager._remove_key_listener(second, b))
        await wire.event(key_value=b)
        await wire.event(key_value=a)
        assert await seen.get() == "a"
        await wire.change(manager._remove_key_listener(first, a))
        assert seen.empty() and not manager._key_map


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["update", "invalidate"])
async def test_fill_and_mutation_preserve_boolean_neighbor(mode: str) -> None:
    near: NearCache[Any, int] = NearCache("cache", NearCacheOptions(mode=mode, high_units=8), codec)
    start, finish = asyncio.Event(), asyncio.Event()

    async def slow() -> int:
        start.set()
        await finish.wait()
        return 7

    async with asyncio.timeout(2):
        pending = asyncio.create_task(near.read(True, lambda: True, slow))
        try:
            await start.wait()
            assert await near.read(1, lambda: True, AsyncMock(return_value=31)) == 31
            with Mutation(near, [1]):
                assert near.blocked(near.identity(1)) and not near.blocked(near.identity(True))
        finally:
            finish.set()
            assert await pending == 7
    assert await near.read(True, lambda: True, AsyncMock(return_value=0)) == 7


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["update", "invalidate"])
async def test_bulk_requires_matching_wire_key_before_any_admission(mode: str) -> None:
    near: NearCache[Any, int] = NearCache("cache", NearCacheOptions(mode=mode, high_units=8), codec)

    async def rows() -> AsyncIterator[MapEntry[Any, int]]:
        yield MapEntry._from_wire(codec, '\x15"😀"'.encode(), codec.serialize(7))
        yield MapEntry._from_wire(codec, b'\x15{"@class":"math.BigInt","value":"1"}', codec.serialize(56))

    with pytest.raises(ValueError, match="Non-reproducible"):
        await near.read_all({"😀", 1}, lambda: True, AsyncMock(return_value=rows()))
    assert not near.storage and not near._fills
    await near.read("😀", lambda: True, AsyncMock(return_value=7))
    fetch = AsyncMock()
    assert [r.value async for r in await near.read_all({"😀"}, lambda: True, fetch)] == [7]
    fetch.assert_not_called()
