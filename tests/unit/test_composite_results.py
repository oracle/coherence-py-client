# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

from typing import Any, AsyncIterator
from unittest.mock import AsyncMock, MagicMock

import pytest
from google.protobuf.wrappers_pb2 import BytesValue

from coherence import Filters
from coherence import Processors as P
from coherence.cache_service_messages_v1_pb2 import NamedCacheResponse
from coherence.client import NamedCacheClient, NamedCacheClientV1
from coherence.common_messages_v1_pb2 import BinaryKeyAndValue
from coherence.serialization import JSONSerializer, PofSerializer, Serializer
from tests.unit.test_near_invalidation import options, session


def _frame(codec: Serializer, value: Any) -> bytes:
    from coherence import pof

    def arrays(item: Any) -> Any:
        return pof.ObjectArray(tuple(arrays(v) for v in item)) if isinstance(item, list) else item

    return codec.serialize(arrays(value) if codec.format == "pof" else value)


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [0, 1])
@pytest.mark.parametrize("codec", [JSONSerializer(), PofSerializer()])
async def test_composite_results(version: int, codec: Serializer) -> None:
    owner = session()
    owner.format = codec.format
    cache: Any = (NamedCacheClientV1 if version else NamedCacheClient)("test", owner, codec, options())
    cache._events_manager._send = AsyncMock()
    await cache._post_create()
    outgoing: list[BinaryKeyAndValue] = []
    observer: Any = None
    chain: Any = P.nop().and_then(P.nop())
    calls = 0

    def register(target: Any) -> None:
        nonlocal observer
        observer = target

    async def reply(request: Any) -> None:
        nonlocal calls
        calls += 1
        # Mutating an already submitted chain cannot change the expected shape.
        chain.processors.clear()
        if version:
            assert observer.id == request.id
            for row in outgoing:
                response = NamedCacheResponse()
                response.message.Pack(row)
                try:
                    observer._next(response)
                except ValueError as error:
                    observer._err(error)
                    return
            observer._done()

    async def single(request: Any) -> BytesValue:
        await reply(request)
        return BytesValue(value=outgoing[0].value)

    def bulk(request: Any) -> Any:
        stream = MagicMock()
        stream.cancelled.return_value = False

        async def rows() -> AsyncIterator[BinaryKeyAndValue]:
            await reply(request)
            for row in outgoing:
                yield row
            stream.add_done_callback.call_args.args[0](stream)

        it = rows()
        stream.__aiter__.side_effect = lambda: it
        return stream

    if version:
        cache._stream_handler.register_observer = register
        cache._stream_handler.deregister_observer = MagicMock()
        cache._stream_handler.send_proxy_request = reply
    else:
        cache._client_stub.invoke = single
        cache._client_stub.invokeAll = bulk
    try:

        def row(key: str, raw: bytes) -> BinaryKeyAndValue:
            return BinaryKeyAndValue(key=codec.serialize(key), value=raw)

        for malformed in (None, True, [True], [True, True, None]):
            chain = P.nop().and_then(P.nop())
            outgoing = [row("a", _frame(codec, malformed))]
            before = calls
            with pytest.raises(ValueError, match="composite"):
                await cache.invoke("a", P.priority(chain))
            assert calls == before + 1
            chain = P.nop().and_then(P.nop())
            outgoing = [row("a", _frame(codec, [True, True])), row("b", _frame(codec, malformed))]
            rows = await cache.invoke_all(chain, keys={"a", "b"})
            assert (await anext(rows)).value == [True, True]
            with pytest.raises(ValueError, match="composite"):
                await anext(rows)
            assert calls == before + 2
        for bad in [b""] + ([codec.serialize([True, True])] if codec.format == "pof" else []):
            chain = P.nop().and_then(P.nop())
            outgoing = [row("a", bad)]
            with pytest.raises(ValueError, match="composite"):
                await cache.invoke("a", chain)
        chain = P.nop().and_then(P.nop())
        outgoing = [row("a", _frame(codec, [True, [True]]))]
        with pytest.raises(ValueError, match="composite"):
            await cache.invoke("a", P.nop().and_then(chain.when(Filters.always())))
        for raw in (b"", _frame(codec, None)):
            outgoing = [row("a", raw)]
            chain = P.nop().and_then(P.nop())
            assert await cache.invoke("a", chain.when(Filters.never())) is None
        outgoing = [row("a", _frame(codec, [True, None]))]
        chain = P.nop().and_then(P.conditional_put(Filters.always(), None))
        assert await cache.invoke("a", chain) == [True, None]
        outgoing = []
        chain = P.nop().and_then(P.nop())
        omitted = await cache.invoke_all(chain, keys={"a"})
        assert [r async for r in omitted] == []
        outgoing = [row("a", _frame(codec, True))]
        assert await cache.invoke("a", P.nop()) is True
    finally:
        await cache.release()
