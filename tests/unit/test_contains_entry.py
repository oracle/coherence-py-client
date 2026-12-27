# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from google.protobuf.wrappers_pb2 import BoolValue

from coherence import _pof
from coherence.cache_service_messages_v1_pb2 import NamedCacheRequest, NamedCacheRequestType, NamedCacheResponse
from coherence.common_messages_v1_pb2 import BinaryKeyAndValue
from coherence.messages_pb2 import ContainsEntryRequest
from coherence.serialization import JSONSerializer, PofSerializer, Serializer
from tests.unit.test_pof_frames import client


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [0, 1])
@pytest.mark.parametrize("codec", [JSONSerializer(), PofSerializer()])
async def test_contains_entry_is_a_single_server_operation(version: int, codec: Serializer) -> None:
    cache = client(version, codec)
    key = _pof.Int64(1) if isinstance(codec, PofSerializer) else "key"
    value = _pof.Int32(1) if isinstance(codec, PofSerializer) else False
    sent = []
    failure = RuntimeError("server failed")
    results = iter([True, False, failure])

    async def send(request: Any) -> Any:
        sent.append(request)
        result = next(results)
        if not version:
            if isinstance(result, Exception):
                raise result
            return BoolValue(value=result is True)
        observer = cache._stream_handler._observers[request.id]
        reply = NamedCacheResponse()
        reply.message.Pack(BoolValue(value=result is True))
        observer._next(reply)
        if isinstance(result, Exception):
            observer._err(result)
        else:
            observer._done()

    if version:
        cache.cache_id = cache._request_factory.cache_id = 71
        target = patch.object(cache._stream_handler, "send_proxy_request", send)
    else:
        target = patch.object(cache._client_stub, "containsEntry", send)
    with target, patch.object(cache, "_near_cache", MagicMock()) as near:
        assert await cache.contains_entry(key, value) is True
        assert await cache.contains_entry(key, None) is False
        with pytest.raises(RuntimeError, match="server failed"):
            await cache.contains_entry(key, value)
        assert not near.mock_calls
        assert len(sent) == 3
        cache._session._wait_for_ready = AsyncMock(side_effect=TimeoutError())
        with pytest.raises(TimeoutError):
            await cache.contains_entry(key, value)
        assert len(sent) == 3

    for request, expected in zip(sent, (value, None, value), strict=True):
        if version:
            outer = NamedCacheRequest()
            assert request.message.Unpack(outer)
            assert outer.type == NamedCacheRequestType.ContainsEntry and outer.cacheId == 71
            pair: BinaryKeyAndValue | ContainsEntryRequest = BinaryKeyAndValue()
            assert outer.message.Unpack(pair)
        else:
            assert isinstance(request, ContainsEntryRequest)
            assert (request.scope, request.cache, request.format) == ("inventory", "accounts", codec.format)
            pair = request
        assert pair.key == codec.serialize_key(key)
        assert pair.value == codec.serialize(expected)
    if version:
        cache.cache_id = 0
    await cache.release()
    with pytest.raises(RuntimeError, match="released"):
        await cache.contains_entry(key, value)
