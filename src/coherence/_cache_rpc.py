# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Request matching on a dedicated, single-caller CacheService stream."""

from __future__ import annotations

from typing import Any, TypeVar

import grpc

from . import cache_service_messages_v1_pb2 as pb
from ._messaging import RemoteError, pack, unpack
from .proxy_service_messages_v1_pb2 import ProxyRequest, ProxyResponse
from .util import ResponseTransformer, UnaryDispatcher

T = TypeVar("T")


async def read_response(rpc: Any, expected: int) -> ProxyResponse:
    while True:
        frame = await rpc.read()
        if frame is grpc.aio.EOF:
            raise ConnectionError("CacheService stream ended before completion")
        if frame.HasField("heartbeat") or frame.id == 0:
            # This stream never owns listeners or the ordinary handle's cache ID.
            continue
        if frame.id != expected:
            raise ValueError("Unexpected CacheService response ID")
        if frame.HasField("error"):
            raise RemoteError(frame.error.message)
        return frame


async def unary(
    rpc: Any, request_id: int, body: pb.NamedCacheRequest, transformer: ResponseTransformer[T] | None = None
) -> T:
    request = ProxyRequest(id=request_id, message=pack(body))
    # A single caller drives the stream. Its outer deadline covers all three
    # steps. Reuse the ordinary unary result, cache ID and cardinality checks.
    response: UnaryDispatcher[T] = UnaryDispatcher(0, request, transformer, cache_id=body.cacheId)
    await rpc.write(request)
    while True:
        frame = await read_response(rpc, request_id)
        if frame.HasField("complete"):
            response._done()
            return response.result()
        if not frame.HasField("message"):
            raise ValueError("Unexpected CacheService response")
        response._next(unpack(frame.message, pb.NamedCacheResponse()))
