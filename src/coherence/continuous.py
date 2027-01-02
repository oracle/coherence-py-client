# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Shared, server-maintained definitions on gRPC and native Extend."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, Generic, TypeVar, cast

from . import _pof
from . import aggregator as a
from . import cache_service_messages_v1_pb2 as pb
from . import pof
from ._cache_rpc import read_response, unary
from ._messaging import pack, timeout
from ._repair import _validate_predicate
from .cache_service_messages_v1_pb2 import ContinuousAggregationRequest as Definition
from .event import MapLifecycleEvent
from .filter import Filter, Filters
from .proxy_service_v1_pb2_grpc import ProxyServiceStub
from .transport import Transport
from .util import BytesValueTransformer, CacheIdTransformer, RequestFactoryV1

if TYPE_CHECKING:
    from .client import _NearCacheClient

R = TypeVar("R")
_SUPPORTED = (
    a.CountAggregator,
    a.MinAggregator,
    a.MaxAggregator,
    a.SumAggregator,
    a.AverageAggregator,
    a.DistinctValuesAggregator,
)


class ContinuousAggregation(Generic[R]):
    """Frozen definition created with :meth:`NamedMap.continuous_aggregation`.

    Equivalent definitions on the same cache share one registration. Releasing
    the handle or closing the session leaves it intact. A cancelled or failed
    operation may have reached the service. Calls are never replayed.
    """

    def __init__(self, cache: _NearCacheClient[Any, Any], aggregator: a.EntryAggregator[R], predicate: Filter | None):
        self._native = cache.session.transport is Transport.EXTEND
        long_sum = cache.session.format == "pof" and type(aggregator) is a.LongSumAggregator
        supported = (a.CountAggregator,) if self._native else _SUPPORTED
        if (type(aggregator) not in supported and not long_sum) or (
            isinstance(aggregator, a.AbstractComparableAggregator) and aggregator.comparator is not None
        ):
            raise ValueError("Unsupported continuous aggregator")
        if predicate is None:
            predicate = Filters.always()
        _validate_predicate(predicate)
        self._cache = cache
        self._filter = cache._serializer.serialize_control(predicate)
        self._agent = cache._serializer.serialize_control(aggregator)
        self._result_type = pof.Int64 if long_sum else pof.Int32 if self._native else None

    def _read_result(self, frame: bytes) -> R | None:
        # Known native/LongSum scalars never invoke an application POF reader.
        if not frame and not self._native and self._result_type is pof.Int64:
            return None  # A completed v1 scalar response can carry transport null.
        value = _pof._Reader(frame, framed=True).root()
        if type(value) is not self._result_type and not (value is None and self._result_type is pof.Int64):
            raise ValueError("Invalid continuous aggregate result")
        return cast(R | None, value)

    async def register(self) -> None:
        """Install this definition and wait for the service to acknowledge it."""
        await self._execute(Definition.Register)

    async def query(self) -> R | None:
        """Return the maintained result, which may be null for an empty selection."""
        return await self._execute(Definition.Query)

    async def remove(self) -> None:
        """Remove this definition for all clients. Only remove a definition you own."""
        await self._execute(Definition.Remove)

    async def _execute(self, operation: Definition.Operation) -> R | None:
        from .client import _wait_for_cache

        cache = self._cache
        session = cache.session
        if self._native:
            from ._extend_client import _ExtendCache

            assert isinstance(cache, _ExtendCache)
            result = await cache._continuous(self._filter, self._agent, operation)
            return self._read_result(cast(bytes, result)) if operation == Definition.Query else None
        if session.options.guarded_cache_operations is True:
            return await self._guarded(operation)
        async with asyncio.timeout(timeout(session)):
            await _wait_for_cache(cache)
            rpc = ProxyServiceStub(session.channel).subChannel(wait_for_ready=session._ready_enabled)

            def stop(_: str) -> None:
                rpc.cancel()

            events = (MapLifecycleEvent.RELEASED, MapLifecycleEvent.DESTROYED)
            for event in events:
                cache._emitter.on(event.value, stop)
            try:
                return await self._run(rpc, operation)
            finally:
                for event in events:
                    cache._emitter.off(event.value, stop)
                rpc.cancel()

    async def _guarded(self, operation: Definition.Operation) -> R | None:
        from .capabilities import CacheOperation, _control
        from .client import NamedCacheClientV1

        cache = self._cache
        assert isinstance(cache, NamedCacheClientV1)
        definition = Definition(operation=operation, filter=self._filter, aggregator=self._agent)
        async with _control(cache) as stream:
            reply = await stream.guarded(
                CacheOperation.CONTINUOUS_AGGREGATION,
                pack(definition),
                operation == Definition.Query,
                mutation=operation != Definition.Query,
                allow_zero=True,
            )
            if reply is None:
                return None
            value = BytesValueTransformer[R](
                cache._serializer, control_result=True, aggregate=self._read_result if self._result_type else None
            ).transform(reply)
            stream.check()
            return value

    async def _run(self, rpc: Any, operation: Definition.Operation) -> R | None:
        from .client import OperationNotSupportedError

        cache = self._cache
        session = cache.session
        init = RequestFactoryV1.init_sub_channel(session.scope, session.format, protocol_version=2)
        await rpc.write(init)
        header = await read_response(rpc, init.id)
        if header.HasField("init") and header.init.protocolVersion == 1:
            raise OperationNotSupportedError("Continuous aggregation requires CacheService protocol 2")
        if not header.HasField("init") or header.init.protocolVersion != 2:
            raise ConnectionError("Invalid CacheService protocol 2 negotiation")

        ensure = pb.NamedCacheRequest(type=pb.EnsureCache, message=pack(pb.EnsureCacheRequest(cache=cache.name)))
        target = await unary(rpc, init.id + 1, ensure, CacheIdTransformer(cache._serializer))
        if not cache.active or session.closed:
            raise RuntimeError("Cache released or session closed during continuous aggregation")
        definition = Definition(operation=operation, filter=self._filter, aggregator=self._agent)
        request = pb.NamedCacheRequest(type=pb.ContinuousAggregation, cacheId=target, message=pack(definition))
        decoder = (
            BytesValueTransformer[R](
                cache._serializer, control_result=True, aggregate=self._read_result if self._result_type else None
            )
            if operation == Definition.Query
            else None
        )
        return await unary(rpc, init.id + 2, request, decoder)
