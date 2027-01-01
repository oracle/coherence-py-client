# Copyright (c) 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Write fences follow the submitted key frames, including encoding side effects."""

import asyncio
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from google.protobuf.wrappers_pb2 import BoolValue, BytesValue

from coherence.cache_service_messages_v1_pb2 import NamedCacheRequest, NamedCacheResponse, PutAllRequest, PutRequest
from coherence.cache_service_messages_v1_pb2 import ReplaceMappingRequest as V1ReplaceMappingRequest
from coherence.client import NamedCacheClient, NamedCacheClientV1
from coherence.common_messages_v1_pb2 import BinaryKeyAndValue
from tests.unit.test_bulk_freeze import Key, Value, codec
from tests.unit.test_near_invalidation import options, session

METHODS = ("put", "put_if_absent", "put_all", "remove", "remove_mapping", "replace", "replace_mapping")


@pytest.mark.parametrize("version", [0, 1])
@pytest.mark.parametrize("format", ["json", "pof"])
@pytest.mark.parametrize("method", METHODS)
@pytest.mark.parametrize("outcome", ["success", "rejected", "error", "cancelled"])
@pytest.mark.asyncio
async def test_frozen_targets_fence_all_fronts(version: int, format: str, method: str, outcome: str) -> None:
    serializer = codec(format)
    owner = session()
    owner.format = format
    cache: Any = (NamedCacheClientV1 if version else NamedCacheClient)("frozen", owner, serializer, options())
    cache._events_manager._send = AsyncMock()
    await cache._post_create()
    original = serializer.serialize_key(Key(7))
    identity = serializer._key_identity(original)
    other = serializer._key_identity(serializer.serialize_key("unrelated"))
    stored = "old"
    cache._get_remote = AsyncMock(side_effect=lambda k, d: stored if isinstance(k, Key) else "unrelated")
    readers = [await cache.near(), await cache.near()]
    fronts = [cache._near_cache, *(reader._front for reader in readers)]
    key = Key(7)
    value = Value(lambda: setattr(key, "number", 99))
    entries = {key: value}
    sent: list[tuple[bytes, ...]] = []

    def capture(request: Any) -> None:
        nonlocal stored
        payload = request
        if version:
            named = NamedCacheRequest()
            assert request.message.Unpack(named)
            cls = {
                "put": PutRequest,
                "put_if_absent": PutRequest,
                "put_all": PutAllRequest,
                "remove": BytesValue,
                "remove_mapping": BinaryKeyAndValue,
                "replace": BinaryKeyAndValue,
                "replace_mapping": V1ReplaceMappingRequest,
            }[method]
            payload = cls()
            assert named.message.Unpack(payload)
        if method == "put_all":
            frames = tuple(row.key for row in (payload.entries if version else payload.entry))
        else:
            frames = (payload.value if version and method == "remove" else payload.key,)
        sent.append(frames)
        assert frames == (original,)
        assert key.number == 99
        for front in fronts:
            assert identity not in front.storage
            assert other in front.storage
        stored = "old" if outcome == "rejected" else "new"
        if outcome == "error":
            raise RuntimeError("ambiguous write")
        if outcome == "cancelled":
            raise asyncio.CancelledError()

    def result() -> Any:
        if method in ("remove_mapping", "replace_mapping"):
            return BoolValue(value=outcome != "rejected")
        return BytesValue(value=serializer.serialize(None))

    async def send(request: Any) -> None:
        capture(request)
        response = NamedCacheResponse()
        response.message.Pack(result())
        observer = cache._stream_handler._observers[request.id]
        if method != "put_all":
            observer._next(response)
        observer._done()

    async def dispatch(request: Any) -> Any:
        capture(request)
        return result()

    try:
        for reader in (cache, *readers):
            assert await reader.get(Key(7)) == "old"
            assert await reader.get("unrelated") == "unrelated"
        if version:
            cache._stream_handler.send_proxy_request = send
        else:
            setattr(
                cache._client_stub,
                {
                    "put_if_absent": "putIfAbsent",
                    "put_all": "putAll",
                    "remove_mapping": "removeMapping",
                    "replace_mapping": "replaceMapping",
                }.get(method, method),
                dispatch,
            )
        args: tuple[Any, ...]
        if method == "put_all":
            args = (entries,)
        elif method == "remove":
            args = (key,)
        elif method == "replace_mapping":
            args = (key, "old", value)
        else:
            args = (key, value)
        encode = serializer.serialize_key

        def key_frame(k: Any) -> bytes:
            frame = encode(k)
            if method == "remove" and k is key:
                key.number = 99
            return frame

        with patch.object(serializer, "serialize_key", key_frame):
            if outcome == "error":
                with pytest.raises(RuntimeError, match="ambiguous write"):
                    await getattr(cache, method)(*args)
            elif outcome == "cancelled":
                with pytest.raises(asyncio.CancelledError):
                    await getattr(cache, method)(*args)
            else:
                await getattr(cache, method)(*args)
        assert sent == [(original,)]
        for reader in (cache, *readers):
            assert await reader.get(Key(7)) == stored
            assert await reader.get("unrelated") == "unrelated"
        assert cache._get_remote.await_count == 9
    finally:
        await cache.release()
