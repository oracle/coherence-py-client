# Copyright (c) 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Per-operation observations and private, stream-local dispatch guards."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from enum import IntEnum
from typing import TYPE_CHECKING, Any

import grpc
from google.protobuf.any_pb2 import Any as Envelope

from . import cache_service_messages_v1_pb2 as pb
from ._expiry import CacheServiceInfo
from ._messaging import RemoteError, pack, timeout, unpack
from .proxy_service_messages_v1_pb2 import ProxyRequest, ProxyResponse
from .proxy_service_v1_pb2_grpc import ProxyServiceStub
from .transport import Transport
from .util import RequestFactoryV1

if TYPE_CHECKING:
    from .client import NamedCacheClientV1, NamedMap
    from .util import UnaryDispatcher


class CacheOperation(IntEnum):
    """Stable contracts, distinct from request numbers and Python method names."""

    ORDERED_PAGES = 1
    BULK_EXPIRY = 2
    CONDITIONAL_EXPIRY = 3
    CONTINUOUS_AGGREGATION = 4
    MANAGED_TRIGGER = 5


class CapabilityState(IntEnum):
    """Evidence from the serving route and required storage owners."""

    UNKNOWN = 0
    SUPPORTED = 1
    UNSUPPORTED = 2
    UNAVAILABLE = 3


@dataclass(frozen=True, slots=True)
class CacheCapability:
    """Immutable diagnostic. It contains no guard and never authorizes a later call.

    Protocol support describes the original operation on the observed binding.
    Deployment permission is local policy, independent of effective owner evidence.
    Neither serializer selection nor cache readiness establishes owner eligibility.
    """

    operation: int
    transport: Transport
    serializer: str
    client_supported: bool
    protocol_supported: bool
    deployment_allowed: bool
    effective: CapabilityState = CapabilityState.UNKNOWN
    grpc_cache_version: int | None = None
    extend_named_cache_version: int | None = None


class CapabilityError(RuntimeError):
    """Fresh discovery did not establish support; no guarded handler was sent."""

    def __init__(self, operation: int, state: CapabilityState):
        self.operation = operation
        self.state = state
        super().__init__(f"Cache operation {operation}: {state.name}")


class CacheOperationOutcomeUnknown(ConnectionError):
    """A guarded mutation was dispatched without a complete confirmation.

    The original cause is retained. Reconcile independently before deciding to
    retry. This does not claim rollback after a matching remote rejection.
    """


def _ids(operations: Sequence[int]) -> tuple[int, ...]:
    copied = tuple(operations)
    if not 1 <= len(copied) <= 32 or any(
        type(op) not in (int, CacheOperation) or not 1 <= op <= 0xFFFFFFFF for op in copied
    ):
        raise ValueError("Expected 1 to 32 distinct nonzero uint32 operation IDs")
    if len(set(copied)) != len(copied):
        raise ValueError("Duplicate cache operation")
    return tuple(int(op) for op in copied)


def _results(response: pb.NamedCacheResponse, target: int, ids: tuple[int, ...]) -> list[pb.CacheCapability]:
    if response.type != pb.Message or response.cacheId != target or len(response.message.value) > 65536:
        raise ValueError("Invalid capability response envelope")
    report = unpack(response.message, pb.CacheCapabilitiesResponse())
    if len(report.results) != len(ids):
        raise ValueError("Incomplete capability report")
    for expected, row in zip(ids, report.results):
        if (
            row.operation != expected
            or row.state not in (0, 1, 2, 3)
            or len(row.guard) != (16 if row.state == CapabilityState.SUPPORTED else 0)
        ):
            raise ValueError("Invalid capability operation, state or guard")
    return list(report.results)


def _wrapped(operation: int, result: pb.CacheCapability, payload: Envelope) -> Envelope:
    if result.state != CapabilityState.SUPPORTED:
        raise CapabilityError(operation, CapabilityState(result.state))
    return pack(pb.GuardedCacheRequest(operation=operation, guard=result.guard, message=payload))


class _Control:
    """One caller, one ensured cache, no retained evidence or automatic recovery."""

    def __init__(self, cache: NamedCacheClientV1[Any, Any], rpc: Any):
        self.cache, self.rpc = cache, rpc
        self.target = self.version = self.sequence = 0
        self.closed = False
        self.expiry = CacheServiceInfo(1, None, False, False)
        self.generation = cache._events_manager._generation
        self.ordinary = cache._stream_handler._stream
        self.ordinary_id = cache.cache_id

    def invalidate(self, *_: Any) -> None:
        self.closed = True
        self.rpc.cancel()

    def check(self) -> None:
        cache = self.cache
        if (
            self.closed
            or not cache.active
            or cache.session.closed
            or self.generation != cache._events_manager._generation
            or self.ordinary is not cache._stream_handler._stream
            or self.ordinary_id != cache.cache_id
        ):
            raise ConnectionError("Cache capability stream invalidated")

    async def read(self) -> ProxyResponse:
        while True:
            self.check()
            frame = await self.rpc.read()
            self.check()
            if frame is grpc.aio.EOF:
                raise ConnectionError("Capability stream ended before completion")
            if frame.id == 0 and frame.HasField("heartbeat"):
                continue
            if frame.id == 0 and frame.HasField("message"):
                event = unpack(frame.message, pb.NamedCacheResponse())
                if self.target and event.cacheId == self.target and event.type in (pb.Truncated, pb.Destroyed):
                    self.invalidate()
                    raise ConnectionError("Ensured cache changed during capability operation")
            if frame.id != self.sequence:
                raise ValueError("Unexpected capability response ID")
            return frame

    async def open(self) -> None:
        session = self.cache.session
        init = RequestFactoryV1.init_sub_channel(session.scope, session.format, protocol_version=4)
        self.sequence = init.id
        self.check()
        await self.rpc.write(init)
        reply = await self.read()
        if reply.HasField("error"):
            raise RemoteError(reply.error.message)
        if not reply.HasField("init") or not 1 <= reply.init.protocolVersion <= 4:
            raise ValueError("Invalid CacheService 4-1 negotiation")
        self.version = reply.init.protocolVersion
        self.expiry = CacheServiceInfo._v1(reply.init.proxyMemberUuid, session.options.verified_v1_expiry)
        ensured = await self.exchange(pb.EnsureCache, pack(pb.EnsureCacheRequest(cache=self.cache.name)), True)
        if ensured is None or ensured.cacheId <= 0 or ensured.HasField("message"):
            raise ValueError("Invalid capability cache ID")
        self.target = ensured.cacheId

    async def exchange(
        self,
        kind: pb.NamedCacheRequestType,
        payload: Envelope,
        value: bool,
        *,
        mutation: bool = False,
        allow_zero: bool = False,
        claim: Callable[[], None] | None = None,
    ) -> pb.NamedCacheResponse | None:
        self.check()
        self.sequence += 1
        body = pb.NamedCacheRequest(type=kind, message=payload)
        if self.target:
            body.cacheId = self.target
        request = ProxyRequest(id=self.sequence, message=pack(body))
        if claim is not None:
            claim()
        try:
            await self.rpc.write(request)
            return await self._completion(value, allow_zero)
        except RemoteError:
            raise
        except BaseException as error:
            if mutation:
                unknown = CacheOperationOutcomeUnknown("Guarded mutation confirmation was lost; no replay")
                task = asyncio.current_task()
                if isinstance(error, asyncio.CancelledError) and task and task.cancelling():
                    raise error from unknown
                raise unknown from error
            raise

    async def _completion(self, value: bool, allow_zero: bool) -> pb.NamedCacheResponse | None:
        received = None
        while True:
            frame = await self.read()
            if frame.HasField("error"):
                if received is not None:
                    raise ValueError("Error after a capability operation result")
                raise RemoteError(frame.error.message)
            if frame.HasField("complete"):
                if value != (received is not None):
                    raise ValueError("Missing capability operation result")
                return received
            if not frame.HasField("message") or received is not None or not value:
                raise ValueError("Unexpected capability operation response")
            received = unpack(frame.message, pb.NamedCacheResponse())
            self._validate_reply(received, allow_zero)

    def _validate_reply(self, received: pb.NamedCacheResponse, allow_zero: bool) -> None:
        accepted = (0, self.target) if allow_zero else (self.target,)
        if received.type != pb.Message or self.target and received.cacheId not in accepted:
            raise ValueError("Unexpected capability response cache or type")

    def check_cancellation(self, error: asyncio.CancelledError) -> None:
        # grpc.aio also raises CancelledError when invalidate() cancels the RPC.
        # Only cancellation of this caller's task retains task-cancel semantics.
        task = asyncio.current_task()
        if self.closed and task and not task.cancelling():
            raise ConnectionError("Capability stream invalidated") from error

    async def probe(self, ids: tuple[int, ...]) -> list[pb.CacheCapability]:
        if self.version != 4:
            raise CapabilityError(ids[0], CapabilityState.UNKNOWN)
        reply = await self.exchange(pb.CacheCapabilities, pack(pb.CacheCapabilitiesRequest(operations=ids)), True)
        assert reply is not None
        self.check()
        return _results(reply, self.target, ids)

    async def guarded(
        self,
        operation: int,
        payload: Envelope,
        value: bool,
        *,
        mutation: bool = False,
        allow_zero: bool = False,
        claim: Callable[[], None] | None = None,
    ) -> pb.NamedCacheResponse | None:
        frozen = Envelope()
        frozen.CopyFrom(payload)
        result = (await self.probe((operation,)))[0]
        self.check()
        return await self.exchange(
            pb.ExecuteGuarded,
            _wrapped(operation, result, frozen),
            value,
            mutation=mutation,
            allow_zero=allow_zero,
            claim=claim,
        )


@asynccontextmanager
async def _control(cache: NamedCacheClientV1[Any, Any], metadata: Any = None) -> AsyncIterator[_Control]:
    from .client import _wait_for_cache
    from .event import MapLifecycleEvent

    async with asyncio.timeout(timeout(cache.session)):
        await _wait_for_cache(cache)
        kwargs = {"wait_for_ready": cache.session._ready_enabled}
        if metadata is not None:
            kwargs["metadata"] = metadata
        rpc = ProxyServiceStub(cache.session.channel).subChannel(**kwargs)
        stream = _Control(cache, rpc)
        cache._capability_calls.add(stream)
        cache._events_manager._gap_handlers.add(stream.invalidate)
        events = (MapLifecycleEvent.RELEASED, MapLifecycleEvent.DESTROYED, MapLifecycleEvent.TRUNCATED)
        for event in events:
            cache._internal_emitter.on(event.value, stream.invalidate)
        try:
            await stream.open()
            yield stream
        except asyncio.CancelledError as error:
            stream.check_cancellation(error)
            raise
        finally:
            for event in events:
                cache._internal_emitter.off(event.value, stream.invalidate)
            cache._events_manager._gap_handlers.discard(stream.invalidate)
            cache._capability_calls.discard(stream)
            stream.invalidate()


def _support(operation: int, native: bool, version: int) -> tuple[bool, bool]:
    if operation == CacheOperation.ORDERED_PAGES:
        client = not native and version > 0
        return client, client and version >= 3
    if operation == CacheOperation.CONTINUOUS_AGGREGATION:
        client = native or version > 0
        return client, client and version >= (13 if native else 2)
    if operation in (CacheOperation.BULK_EXPIRY, CacheOperation.CONDITIONAL_EXPIRY):
        return True, not native or version >= 10
    return False, False


def _allowed(cache: NamedMap[Any, Any], operation: int, client: bool, expiry: CacheServiceInfo) -> bool:
    if cache.session.transport is Transport.EXTEND:
        return client
    if operation == CacheOperation.BULK_EXPIRY:
        return expiry.bulk_expiry and cache.cache_service_info.bulk_expiry
    if operation == CacheOperation.CONDITIONAL_EXPIRY:
        return expiry.conditional_expiry and cache.cache_service_info.conditional_expiry
    return client


def _describe(
    cache: NamedMap[Any, Any],
    ids: tuple[int, ...],
    version: int,
    expiry: CacheServiceInfo,
    states: Sequence[CapabilityState] | None = None,
) -> tuple[CacheCapability, ...]:
    session = cache.session
    native = session.transport is Transport.EXTEND
    reports = []
    for index, operation in enumerate(ids):
        client, protocol = _support(operation, native, version)
        reports.append(
            CacheCapability(
                operation,
                session.transport,
                session.format,
                client,
                protocol,
                _allowed(cache, operation, client, expiry),
                states[index] if states is not None else CapabilityState.UNKNOWN,
                None if native else version,
                version or None if native else None,
            )
        )
    return tuple(reports)


async def _probe(cache: NamedMap[Any, Any], operations: Sequence[int]) -> tuple[CacheCapability, ...]:
    from .client import NamedCacheClientV1

    ids = _ids(operations)
    if not cache.active or cache.session.closed:
        raise RuntimeError("Cache is closed")
    if isinstance(cache, NamedCacheClientV1):
        async with _control(cache) as stream:
            rows = await stream.probe(ids) if stream.version == 4 else None
            stream.check()
            return _describe(
                cache,
                ids,
                stream.version,
                stream.expiry,
                [CapabilityState(r.state) for r in rows] if rows is not None else None,
            )
    version = (
        cache.session.capabilities.extend_named_cache_version or 0 if cache.session.transport is Transport.EXTEND else 0
    )
    return _describe(cache, ids, version, CacheServiceInfo(0, None, True, True))


async def _dispatch_expiry(dispatcher: UnaryDispatcher[Any], handler: Any) -> None:
    cache = handler._events_manager._named_map
    body = unpack(dispatcher._request.message, pb.NamedCacheRequest())
    operation = CacheOperation.BULK_EXPIRY if body.type == pb.PutAll else CacheOperation.CONDITIONAL_EXPIRY
    if body.type not in (pb.PutAll, pb.PutIfAbsent):
        raise ValueError("Unsupported guarded expiry request")
    payload = unpack(body.message, pb.PutAllRequest() if body.type == pb.PutAll else pb.PutRequest())
    async with _control(cache) as stream:

        def permission() -> None:
            if dispatcher._expiry is not cache.cache_service_info:
                raise ConnectionError("Expiry permission changed before guarded dispatch")
            stream.expiry._require(payload.ttl, bulk=body.type == pb.PutAll)

        permission()
        reply = await stream.guarded(
            operation,
            body.message,
            dispatcher._transformer is not None,
            mutation=True,
            allow_zero=body.type == pb.PutIfAbsent,
            claim=permission,
        )
        if reply is not None:
            dispatcher._cache_id = stream.target
            dispatcher._next(reply)
        dispatcher._done()


def _legacy_expiry(cache: NamedMap[Any, Any], ttl: int | None, operation: CacheOperation) -> None:
    if ttl and cache.session.options.guarded_cache_operations is True:
        raise CapabilityError(operation, CapabilityState.UNKNOWN)
