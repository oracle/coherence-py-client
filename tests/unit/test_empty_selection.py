# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Empty key sets must never encode an unrestricted execution."""

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from coherence import Aggregators, Filters, Processors
from coherence.cache_service_messages_v1_pb2 import ExecuteRequest
from coherence.client import NamedCacheClient, NamedCacheClientV1
from coherence.pof import Int32, UnsupportedType
from coherence.serialization import JSONSerializer, PofSerializer, Serializer
from tests.unit.test_near_invalidation import options, session
from tests.unit.test_pof_controls import factories, unpack


@pytest.mark.parametrize("codec", [JSONSerializer(), PofSerializer()])
@pytest.mark.parametrize("action", ["invoke_all_request", "aggregate_request"])
def test_wire_selectors(codec: Serializer, action: str) -> None:
    v0, v1 = factories(codec)
    control = Processors.nop() if action == "invoke_all_request" else Aggregators.count()
    make = getattr(v0, action)
    empty = make(control, keys=set())
    assert not empty.keys and empty.filter == codec.serialize_control(Filters.never())
    assert empty.SerializeToString() != make(control).SerializeToString()
    unrestricted = make(control, keys=None)
    assert not unrestricted.filter and not unrestricted.keys
    singleton = make(control, keys={"a"})
    assert list(singleton.keys) == [codec.serialize_key("a")] and not singleton.filter
    assert make(control, filter=Filters.always()).filter == codec.serialize_control(Filters.always())

    # In v1 the empty repeated field is inside an explicitly selected message.
    make_v1 = getattr(v1, action)
    selected = unpack(make_v1(control, keys=set()), ExecuteRequest())
    assert selected.keys.HasField("keys") and not selected.keys.keys.values
    assert not unpack(make_v1(control), ExecuteRequest()).HasField("keys")
    for factory in (make, make_v1):
        with pytest.raises(ValueError, match="mutually exclusive"):
            factory(control, keys=set(), filter=Filters.always())


@pytest.mark.parametrize("codec", [JSONSerializer(), PofSerializer()])
@pytest.mark.parametrize("version", [0, 1])
@pytest.mark.asyncio
async def test_empty_invoke_is_local(codec: Serializer, version: int) -> None:
    owner = session()
    owner.format = codec.format
    cache: Any = (NamedCacheClientV1 if version else NamedCacheClient)("scores", owner, codec, options())
    cache._events_manager._send = AsyncMock()
    await cache._post_create()
    send = MagicMock(side_effect=AssertionError("empty invocation dispatched"))
    if version:
        cache._stream_handler.send_proxy_request = send
    else:
        cache._client_stub.invokeAll = send
    value = Int32(7) if codec.format == "pof" else 7
    cache._get_remote = AsyncMock(return_value=value)
    try:
        assert await cache.get("a") == value
        processor = Processors.conditional_remove(Filters.always())
        selected: set[str] = set()

        async def ready() -> None:
            selected.add("a")

        owner._wait_for_ready = ready
        rows = await cache.invoke_all(processor, keys=selected)
        assert [row async for row in rows] == []
        await rows.aclose()
        with pytest.raises(StopAsyncIteration):
            await anext(rows)
        await (await cache.invoke_all(processor, keys=set())).aclose()
        with pytest.raises(ValueError, match="mutually exclusive"):
            await cache.invoke_all(processor, keys=set(), filter=Filters.always())
        assert await cache.get("a") == value
        cache._get_remote.assert_awaited_once()
        send.assert_not_called()
    finally:
        await cache.release()


def test_pof_query_recorder_still_disallows_explicit_keys() -> None:
    for factory in factories(PofSerializer()):
        with pytest.raises(UnsupportedType, match="Explicit key sets"):
            factory.aggregate_request(Aggregators.record(), keys=set())
