# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Verify conditional expiry before serialization, dispatch or near-cache mutation."""

from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from coherence import CacheOptions, NearCacheOptions, pof
from coherence.cache_service_messages_v1_pb2 import NamedCacheRequest, NamedCacheRequestType, PutRequest
from coherence.client import NamedCacheClientV1
from coherence.serialization import JSONSerializer, PofSerializer, Serializer, _FrameSerializer
from coherence.util import RequestFactory, RequestFactoryV1
from tests.unit.test_near_invalidation import session


@pytest.mark.parametrize(
    "serializer,value",
    [
        (JSONSerializer(), 7),
        (PofSerializer(), pof.Int32(7)),
        (_FrameSerializer(PofSerializer()), pof.PofFrame(b"\x15\x41\x07")),
    ],
)
def test_conditional_request(serializer: Serializer, value: Any) -> None:
    v0 = RequestFactory("orders", "scope", serializer)
    v1 = RequestFactoryV1("orders", 1, "scope", serializer, lambda: 1)
    for ttl in (-1, 2000):
        with pytest.raises(ValueError, match="v1 put_if_absent"):
            v1.put_if_absent_request("key", value, ttl)
        legacy = v0.put_if_absent_request("key", value, ttl)
        assert legacy.ttl == ttl and legacy.key == serializer.serialize_key("key")
        assert legacy.value == serializer.serialize(value)

    for dispatch in (v1.put_if_absent_request("key", value), v1.put_if_absent_request("key", value, 0)):
        request = NamedCacheRequest()
        payload = PutRequest()
        assert dispatch._request.message.Unpack(request)
        assert request.type == NamedCacheRequestType.PutIfAbsent and request.message.Unpack(payload)
        assert payload.ttl == 0 and payload.key == serializer.serialize_key("key")
        assert payload.value == serializer.serialize(value)


@pytest.mark.asyncio
@pytest.mark.parametrize("serializer,value", [(JSONSerializer(), 7), (PofSerializer(), pof.Int32(7))])
@pytest.mark.parametrize("default,explicit", [(0, -1), (0, 1200), (2000, None), (-1, None)])
async def test_guard_precedes_codec_and_mutation(
    serializer: Serializer, value: Any, default: int, explicit: int | None
) -> None:
    options = CacheOptions(default, NearCacheOptions(mode="invalidate", high_units=4))
    cache: Any = NamedCacheClientV1("orders", session(), serializer, options)
    cache._events_manager._send = AsyncMock()
    cache._stream_handler.send_proxy_request = AsyncMock()
    await cache._post_create()
    try:
        cache._get_remote = AsyncMock(return_value=value)
        assert await cache.get("key") == value
        with patch.object(serializer, "serialize_key") as encode_key, patch.object(serializer, "serialize") as encode:
            with pytest.raises(ValueError, match="v1 put_if_absent"):
                await cache.put_if_absent("key", value, ttl=explicit)
            encode_key.assert_not_called()
            encode.assert_not_called()
        cache._stream_handler.send_proxy_request.assert_not_called()
        assert not cache._stream_handler._observers
        assert await cache.get("key") == value
        cache._get_remote.assert_awaited_once()
        assert cache.near_cache_stats.invalidations == 0
    finally:
        await cache.release()
