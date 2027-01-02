# Copyright (c) 2022, 2027, Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

from __future__ import annotations

import abc
import asyncio
import logging
import math
import os
import sys
import textwrap
import time
import uuid
from asyncio import Task
from contextlib import asynccontextmanager
from inspect import iscoroutinefunction
from typing import (
    Any,
    AsyncIterator,
    Awaitable,
    Callable,
    Final,
    Generic,
    Iterable,
    Literal,
    Optional,
    Sequence,
    Set,
    Tuple,
    TypeVar,
    cast,
    no_type_check,
    overload,
)
from weakref import WeakSet

# noinspection PyPackageRequirements
import grpc
from google.protobuf.json_format import MessageToJson
from grpc.aio import Channel, StreamStreamMultiCallable
from pymitter import EventEmitter

from . import queue_service_messages_v1_pb2 as queue_pb
from ._aggregate_result import aggregate_decoder
from ._expiry import UNVERIFIED, CacheServiceInfo, VerifiedV1Expiry
from ._expiry import snapshot as _expiry_snapshot
from ._messaging import Messaging
from ._near import NearCache
from ._pof_query import decode_record, record_mode
from ._processor_result import processor_decoder
from ._query_keys import query_keys
from .aggregator import AverageAggregator, EntryAggregator, PriorityAggregator, SumAggregator
from .bundle import ReadBundler, ReadResult
from .cache_service_messages_v1_pb2 import MapEventMessage, NamedCacheResponse, ResponseType
from .capabilities import CacheCapability, CacheOperation, _legacy_expiry
from .comparator import Comparator
from .continuous import ContinuousAggregation
from .entry import MapEntry
from .event import (
    MapEvent,
    MapEventType,
    MapLifecycleEvent,
    MapListener,
    ProjectedEvent,
    ProjectionSubscription,
    SessionLifecycleEvent,
    _InternalListener,
    _MapEventsManager,
    _MapEventsManagerV0,
    _MapEventsManagerV1,
)
from .extractor import Extractors, ValueExtractor
from .filter import Filter, KeyAssociatedFilter, PartitionedFilter, _ViewKeys
from .local_cache import CacheStats, NearCacheOptions
from .messages_pb2 import PageRequest
from .near import NearReader, _CacheMutation, _ReaderGroup
from .nslookup import AsyncNSLookup
from .ordered_pages import OrderedQueryPages
from .pof import PofContext, PofFrame
from .processor import EntryProcessor, ExtractorProcessor, _TimedValue
from .proxy_service_messages_v1_pb2 import ProxyRequest, ProxyResponse
from .proxy_service_v1_pb2_grpc import ProxyServiceStub
from .query import QueryPager, _Batches, _size
from .queue import NamedDeque, NamedQueue, _Queues
from .serialization import Serializer, SerializerRegistry, _BulkKeys, _FrameSerializer
from .services_pb2_grpc import NamedCacheServiceStub
from .topic import NamedTopic, _Topics
from .transport import ExtendOptions, SessionCapabilities, Transport, _grpc_capabilities
from .util import (
    Dispatcher,
    PagingDispatcher,
    QueryIterator,
    RequestFactory,
    RequestFactoryV1,
    ResponseObserver,
    StreamingDispatcher,
    UnaryDispatcher,
)
from .view import CacheView, KeyView, ProjectedView, ProposedView, WritableView
from .write_bundle import WriteBundler

_SPECIFY_EXTRACTOR: Final[str] = "A ValueExtractor must be specified"
_SPECIFY_MAP_LISTENER: Final[str] = "A MapListener must be specified"

E = TypeVar("E")
K = TypeVar("K")
V = TypeVar("V")
R = TypeVar("R")
T = TypeVar("T")

COH_LOG = logging.getLogger("coherence")


@asynccontextmanager
async def request_timeout(seconds: float):  # type: ignore
    from . import _TIMEOUT_CONTEXT_VAR

    request_timeout = _TIMEOUT_CONTEXT_VAR.set(seconds)
    try:
        yield
    finally:
        _TIMEOUT_CONTEXT_VAR.reset(request_timeout)


async def _initialize_subchannel(session: Session, stream: Any) -> ProxyResponse:
    """Use the session's negotiated settings for probing, opening and reconnecting."""
    request = RequestFactoryV1.init_sub_channel(scope=session.scope, serialization_format=session.format)
    async with asyncio.timeout(session.options.request_timeout_seconds):
        await stream.write(request)
        response = await stream.read()
    if response is grpc.aio.EOF:
        raise ConnectionError("Proxy closed the stream before initialization")
    if response.HasField("error"):
        raise RuntimeError(f"Proxy rejected initialization for format {session.format!r}: {response.error.message}")
    if response.id != request.id or not response.HasField("init") or response.init.protocolVersion != 1:
        raise RuntimeError("Invalid CacheService v1 initialization response")
    return response


# noinspection PyUnresolvedReferences,PyProtectedMember
class _Handshake:
    def __init__(self, session: Session):
        self._protocol_version: int = 0
        self._proxy_version: str = "unknown"
        self._proxy_member_id: int = 0
        self._session = session
        self._channel: Channel = session.channel
        self._stream: Optional[StreamStreamMultiCallable] = None

    async def handshake(self) -> None:
        stub: ProxyServiceStub = ProxyServiceStub(self._channel)
        stream: StreamStreamMultiCallable = stub.subChannel(wait_for_ready=self._session._ready_enabled)
        try:
            response = await _initialize_subchannel(self._session, stream)
            self._proxy_version = response.init.version
            self._protocol_version = response.init.protocolVersion
            self._proxy_member_id = response.init.proxyMemberId
        except grpc.aio._call.AioRpcError as e:
            error_code: int = e.code().value[0]
            if (
                # Check for StatusCode INTERNAL as work around for
                # grpc issue https://github.com/grpc/grpc/issues/36066
                error_code == grpc.StatusCode.UNIMPLEMENTED.value[0]
                or (error_code == grpc.StatusCode.INTERNAL.value[0] and self._session.format == "json")
            ):
                return
            else:
                raise RuntimeError(
                    f"Unexpected error, {e}, when attempting to handshake with proxy: {e.details()}"
                ) from e
        except asyncio.TimeoutError as e:
            raise RuntimeError("Handshake with proxy timed out") from e
        finally:
            stream.cancel()

    @property
    def protocol_version(self) -> int:
        return self._protocol_version

    @property
    def proxy_version(self) -> str:
        return self._proxy_version

    @property
    def proxy_member_id(self) -> int:
        return self._proxy_member_id


def _check_cache_active(cache: _NearCacheClient[Any, Any]) -> None:
    if not cache.active:
        raise RuntimeError(f"Cache [{cache.name}] has been {'released' if cache.released else 'destroyed'}.")


async def _wait_for_cache(cache: _NearCacheClient[Any, Any]) -> None:
    _check_cache_active(cache)
    try:
        await _wait_for_connection(cache)
    except ConnectionError:
        # Release and destroy also wake pending subscription waits.
        _check_cache_active(cache)
        raise
    _check_cache_active(cache)
    if cache._session.closed is True:
        raise RuntimeError("Session closed during readiness wait")


async def _wait_for_connection(cache: _NearCacheClient[Any, Any]) -> None:
    session = cache._session
    if isinstance(cache, NamedCacheClientV1):
        # Channel and subscription recovery share one admission budget.
        # The request timeout starts separately at dispatch.
        if session._ready_enabled:
            async with asyncio.timeout(session._ready_timeout_seconds):
                await session._wait_for_ready()
                await cache._events_manager._wait_ready(timeout=session._ready_timeout_seconds)
        else:
            await session._wait_for_ready()
            if not cache._events_manager._ready.is_set():
                if not session._ready:
                    raise ConnectionError("Cache is recovering and the connection is not ready")
                # A healthy channel can still need cache-stream repair. Preserve
                # its bounded ACK wait, including protection of near-cache fills.
                await cache._events_manager._wait_ready()
    else:
        await session._wait_for_ready()


@no_type_check
def _pre_call_cache(func):
    def inner(self, *args, **kwargs):
        if not self.active:
            raise RuntimeError("Cache [] has been " + "released" if self.released else "destroyed")

        return func(self, *args, **kwargs)

    async def inner_async(self, *args, **kwargs):
        await _wait_for_cache(self)
        return await func(self, *args, **kwargs)

    if iscoroutinefunction(func):
        return inner_async
    return inner


@no_type_check
def _pre_call_session(func):
    def inner(self, *args, **kwargs):
        if self._closed:
            raise RuntimeError("Session has been closed.")

        return func(self, *args, **kwargs)

    async def inner_async(self, *args, **kwargs):
        if self._closed:
            raise RuntimeError("Session has been closed.")

        return await func(self, *args, **kwargs)

    if iscoroutinefunction(func):
        return inner_async
    return inner


class CacheOptions:
    def __init__(self, default_expiry: int = 0, near_cache_options: Optional[NearCacheOptions] = None):
        """
        Constructs a new CacheOptions which may be used in configuring the behavior of a NamedMap or NamedCache.

        :param default_expiry: the default expiration time, in millis, that will be applied to entries
         inserted into a NamedMap or NamedCache
        :param near_cache_options: the near caching configuration this NamedMap or NamedCache should use
        """
        super().__init__()
        self._default_expiry: int = default_expiry if default_expiry >= 0 else -1
        if near_cache_options is not None and near_cache_options.mode == "none":
            raise ValueError("Listener-free mode requires an independent cache.near() or encoded().near() reader")
        self._near_cache_options = near_cache_options

    def __str__(self) -> str:
        """
        :return: the string representation of this CacheOptions instance.
        """
        result: str = f"CacheOptions(default-expiry={self._default_expiry}"
        result += ")" if self.near_cache_options is None else f", near-cache-options={self.near_cache_options})"
        return result

    def __eq__(self, other: Any) -> bool:
        """
        Compare two CacheOptions for equality.

        :param other: the CacheOptions to compare against
        :return: True if equal otherwise False
        """
        if self is other:
            return True

        if isinstance(other, CacheOptions):
            return self.default_expiry == other.default_expiry and self.near_cache_options == other.near_cache_options

        return False

    @property
    def default_expiry(self) -> int:
        """
        The configured default entry time-to-live.

        :return: the default entry ttl
        """
        return self._default_expiry

    @property
    def near_cache_options(self) -> Optional[NearCacheOptions]:
        """
        The configured NearCacheOptions.

        :return: the configured NearCacheOptions, if any
        """
        return self._near_cache_options


class NamedMap(abc.ABC, Generic[K, V]):
    # noinspection PyUnresolvedReferences
    """
    A Map-based data-structure that manages entries across one or more processes. Entries are typically managed in
    memory, and are often comprised of data that is also stored persistently, on disk.

    With v1, consume results from ``get_all``, ``invoke_all``, ``keys``, ``entries`` and ``values`` promptly.
    Each request can buffer up to 1,024 unread results. If that buffer fills and another result arrives, iteration
    raises ``BufferError`` after the buffered results. Treat the result set as incomplete. Paged queries fetch the
    next page on demand and share one request deadline across pages.

    On both protocols, ``keys``, ``entries`` and ``values`` return a single-consumer ``QueryIterator``. Call
    ``await iterator.aclose()`` when stopping early, or use ``contextlib.aclosing``. Closing discards unread rows,
    wakes a pending read and prevents further pages. Cancelling a read closes the iterator and propagates cancellation.

    :param K:  the type of the map entry keys
    :param V:  the type of the map entry values
    """

    _events_manager: _MapEventsManager[K, V]

    async def probe_capabilities(self, *operations: int) -> tuple["CacheCapability", ...]:
        """Report local, protocol, policy and effective support in request order.

        Use 1 to 32 distinct nonzero operation IDs. Reports contain no dispatch
        guard and are immediately historical. gRPC v1 probes a dedicated stream;
        older peers and native Extend report effective support as UNKNOWN.
        """
        from .capabilities import _probe

        return await _probe(self, operations)

    @property
    def cache_service_info(self) -> CacheServiceInfo:
        """Diagnostic snapshot. A reconnect can change the member before the next write."""
        if not self.active or self.session.closed:
            raise RuntimeError("Cache is closed")
        if isinstance(self, NamedCacheClientV1):
            return self._stream_handler._expiry
        return CacheServiceInfo(0, None, True, True)

    def read_bundler(self, *, max_size: int, delay_millis: int) -> ReadBundler[K, V]:
        """Combine overlapping reads into remote GetAll calls, bypassing near caches."""
        if not isinstance(self, _NearCacheClient):
            raise OperationNotSupportedError("Bundled reads require a remote cache")
        return ReadBundler(self, self._serializer, max_size, delay_millis)

    def write_bundler(self, *, max_size: int, delay_millis: int) -> WriteBundler[K, V]:
        """Collect concurrent puts and removals in admission order without returning previous values."""
        if not isinstance(self, _NearCacheClient):
            raise OperationNotSupportedError("Bundled writes require a remote cache")
        return WriteBundler(self, self._serializer, max_size, delay_millis)

    def encoded(self) -> EncodedCache[K]:
        """Access preframed values on a POF cache without changing the typed handle."""
        if not isinstance(self, (NamedCacheClient, NamedCacheClientV1)):
            raise OperationNotSupportedError("Encoded values require a gRPC cache")
        return EncodedCache(self)

    async def near(self, options: NearCacheOptions | None = None) -> NearReader[K, V]:
        """Open an independent reader. Invalidation is the default. Mode "none" permits stale hits."""
        if not isinstance(self, _NearCacheClient):
            raise OperationNotSupportedError("Near readers require a gRPC cache")
        reader = NearReader(self, options, self._serializer, self._get_remote, self._get_all_remote)
        return await reader._start()

    def continuous_aggregation(
        self, aggregator: EntryAggregator[R], filter: Filter | None = None
    ) -> ContinuousAggregation[R]:
        """Freeze a server-maintained aggregate without registering it.

        gRPC supports count, min, max, sum, average and distinct on CacheService
        protocol 2. POF also supports long_sum. Native Extend supports POF count
        and long_sum on NamedCache 13. Both require compatible storage members.
        Call register(), query() and remove() explicitly; equivalent definitions
        share server state independently of the handle's lifetime.
        """
        from ._extend_client import _ExtendCache

        if not isinstance(self, (NamedCacheClientV1, _ExtendCache)):
            raise OperationNotSupportedError("Continuous aggregation requires gRPC v1 or native Extend")
        if not self.active or self.session.closed:
            raise RuntimeError("Cache released or session closed")
        return ContinuousAggregation(self, aggregator, filter)

    async def listen_projected(
        self,
        extractor: ValueExtractor[V, E],
        callback: Callable[[ProjectedEvent[K, E]], Awaitable[None] | None],
        *,
        predicate: Filter | None = None,
    ) -> ProjectionSubscription[K, V]:
        """Listen for inserts, updates and deletes with server-projected old and new values.

        The optional view predicate selects the original events. The extractor operates
        on materialized values and can be identity, a property, a no-argument method or
        a chain of these. The callback can be synchronous or asynchronous.

        Registration waits for acknowledgement. Events can arrive before it returns.
        Close the returned subscription independently of other listeners.
        """
        if not isinstance(self, _NearCacheClient):
            raise OperationNotSupportedError("Event projections require a gRPC cache")
        await _wait_for_cache(self)
        return await self._events_manager._listen_projected(extractor, callback, predicate)

    async def view(
        self,
        predicate: Filter,
        *,
        max_entries: int = 10_000,
        max_dirty_keys: int = 1_000,
        max_bytes: int = 64 * 1024 * 1024,
        max_pending_bytes: int = 8 * 1024 * 1024,
        recovery_timeout_seconds: float = 30.0,
        verify_interval_seconds: float = 0,
    ) -> CacheView[K, V]:
        """Open a read-only local view after subscribing and reconciling all matching entries.

        Use a deterministic key or value filter. max_entries and max_bytes bound the complete
        result. max_dirty_keys and max_pending_bytes bound work queued for repair.
        Recovery has one deadline across all attempts. A positive verify_interval_seconds
        enables periodic reloads, which temporarily suspend reads. Zero disables them.

        Close the view when finished, or use ``async with await cache.view(predicate) as view``.
        The source cache stays open.
        """
        view = CacheView(
            self,
            predicate,
            max_entries=max_entries,
            max_dirty_keys=max_dirty_keys,
            max_bytes=max_bytes,
            max_pending_bytes=max_pending_bytes,
            recovery_timeout_seconds=recovery_timeout_seconds,
            verify_interval_seconds=verify_interval_seconds,
        )
        return await view._start()

    async def writable_view(
        self,
        predicate: Filter,
        *,
        max_entries: int = 10_000,
        max_dirty_keys: int = 1_000,
        max_bytes: int = 64 * 1024 * 1024,
        max_pending_bytes: int = 8 * 1024 * 1024,
        recovery_timeout_seconds: float = 30.0,
        verify_interval_seconds: float = 0,
    ) -> WritableView[K, V]:
        """Open a full view with atomic key-guarded put and remove.

        Use key comparisons, constant predicates or logical combinations of them.
        Writes execute on the server. The local view catches up asynchronously.
        The limits, verification and recovery options follow ``view()``.
        """
        view = WritableView(
            self,
            predicate,
            max_entries=max_entries,
            max_dirty_keys=max_dirty_keys,
            max_bytes=max_bytes,
            max_pending_bytes=max_pending_bytes,
            recovery_timeout_seconds=recovery_timeout_seconds,
            verify_interval_seconds=verify_interval_seconds,
        )
        return await view._start()

    async def updating_view(
        self,
        predicate: Filter,
        *,
        max_entries: int = 10_000,
        max_dirty_keys: int = 1_000,
        max_bytes: int = 64 * 1024 * 1024,
        max_pending_bytes: int = 8 * 1024 * 1024,
        recovery_timeout_seconds: float = 30.0,
        verify_interval_seconds: float = 0,
    ) -> WritableView[K, V]:
        """Allow changes only to entries that are present and match at execution time.

        The new value can leave the view. Missing keys cannot be inserted.
        """
        view = WritableView(
            self,
            predicate,
            _existing_only=True,
            max_entries=max_entries,
            max_dirty_keys=max_dirty_keys,
            max_bytes=max_bytes,
            max_pending_bytes=max_pending_bytes,
            recovery_timeout_seconds=recovery_timeout_seconds,
            verify_interval_seconds=verify_interval_seconds,
        )
        return await view._start()

    async def proposed_view(
        self,
        predicate: Filter,
        *,
        record: bool = False,
        max_entries: int = 10_000,
        max_dirty_keys: int = 1_000,
        max_bytes: int = 64 * 1024 * 1024,
        max_pending_bytes: int = 8 * 1024 * 1024,
        recovery_timeout_seconds: float = 30.0,
        verify_interval_seconds: float = 0,
    ) -> ProposedView[K, V]:
        """Admit matching proposed scalar values regardless of previous membership.

        Use identity comparisons on strings or signed 32-bit integers, with
        optional key guards joined by AND. Use record=True for direct JSON
        fields or explicitly typed binary POF properties on POF storage.
        Removal checks current membership.
        """
        if type(record) is not bool:
            raise TypeError("record must be a bool")
        view = ProposedView(
            self,
            predicate,
            _record=record,
            max_entries=max_entries,
            max_dirty_keys=max_dirty_keys,
            max_bytes=max_bytes,
            max_pending_bytes=max_pending_bytes,
            recovery_timeout_seconds=recovery_timeout_seconds,
            verify_interval_seconds=verify_interval_seconds,
        )
        return await view._start()

    async def key_view(
        self,
        predicate: Filter,
        *,
        max_entries: int = 10_000,
        max_dirty_keys: int = 1_000,
        max_bytes: int = 64 * 1024 * 1024,
        max_pending_bytes: int = 8 * 1024 * 1024,
        recovery_timeout_seconds: float = 30.0,
        verify_interval_seconds: float = 0,
    ) -> KeyView[K, V]:
        """Open a read-only view of matching keys using lite listeners and key-only queries.

        Limits and recovery follow ``view()``. Only encoded keys count towards resident
        bytes. Use ``contains_key()``, ``size()`` or ``snapshot()`` for local reads.
        """
        view = KeyView(
            self,
            predicate,
            max_entries=max_entries,
            max_dirty_keys=max_dirty_keys,
            max_bytes=max_bytes,
            max_pending_bytes=max_pending_bytes,
            recovery_timeout_seconds=recovery_timeout_seconds,
            verify_interval_seconds=verify_interval_seconds,
        )
        return await view._start()

    @overload
    async def projected_view(
        self,
        predicate: Filter,
        project: Callable[[V | None], Awaitable[E]],
        *,
        max_entries: int = ...,
        max_dirty_keys: int = ...,
        max_bytes: int = ...,
        max_pending_bytes: int = ...,
        recovery_timeout_seconds: float = ...,
        verify_interval_seconds: float = ...,
    ) -> ProjectedView[K, V, E]: ...

    @overload
    async def projected_view(
        self,
        predicate: Filter,
        project: Callable[[V | None], E],
        *,
        max_entries: int = ...,
        max_dirty_keys: int = ...,
        max_bytes: int = ...,
        max_pending_bytes: int = ...,
        recovery_timeout_seconds: float = ...,
        verify_interval_seconds: float = ...,
    ) -> ProjectedView[K, V, E]: ...

    async def projected_view(
        self,
        predicate: Filter,
        project: Callable[[V | None], E | Awaitable[E]],
        *,
        max_entries: int = 10_000,
        max_dirty_keys: int = 1_000,
        max_bytes: int = 64 * 1024 * 1024,
        max_pending_bytes: int = 8 * 1024 * 1024,
        recovery_timeout_seconds: float = 30.0,
        verify_interval_seconds: float = 0,
    ) -> ProjectedView[K, V, E]:
        """Open a read-only local projection of matching source entries.

        A deterministic sync or async callable maps each original value (including
        None) on the view worker. Full values cross the network. Non-null results
        must round-trip through the session serializer. Limits and recovery follow
        ``view()``, with resident bytes charged for keys and projected results.
        """
        view = ProjectedView(
            self,
            predicate,
            project,
            max_entries=max_entries,
            max_dirty_keys=max_dirty_keys,
            max_bytes=max_bytes,
            max_pending_bytes=max_pending_bytes,
            recovery_timeout_seconds=recovery_timeout_seconds,
            verify_interval_seconds=verify_interval_seconds,
        )
        return await view._start()

    async def extracted_view(
        self,
        predicate: Filter,
        extractor: ValueExtractor[V, E] | str,
        *,
        max_entries: int = 10_000,
        max_dirty_keys: int = 1_000,
        max_bytes: int = 64 * 1024 * 1024,
        max_pending_bytes: int = 8 * 1024 * 1024,
        recovery_timeout_seconds: float = 30.0,
        verify_interval_seconds: float = 0,
    ) -> ProjectedView[K, V, E]:
        """Maintain an identity, property or property chain extracted on the server.

        Membership uses the original entry. A null extraction retains its key.
        All scans and repairs extract on the server, including refresh after a gap.
        """
        if isinstance(extractor, str):
            extractor = Extractors.extract(extractor)
        view: ProjectedView[K, V, E] = ProjectedView(
            self,
            predicate,
            None,
            _extractor=extractor,
            max_entries=max_entries,
            max_dirty_keys=max_dirty_keys,
            max_bytes=max_bytes,
            max_pending_bytes=max_pending_bytes,
            recovery_timeout_seconds=recovery_timeout_seconds,
            verify_interval_seconds=verify_interval_seconds,
        )
        return await view._start()

    async def reconcile(
        self,
        keys: Iterable[K],
        predicate: Filter | None = None,
        *,
        max_entries: int,
        max_bytes: int,
    ) -> tuple[MapEntry[K, V], ...]:
        """Read matching source rows in first-request order without opening a view.

        Coalesce serialized key identities, retain mapped nulls, omit absent or
        excluded rows, and bypass near caches. Both capacity limits are positive.
        One deadline covers every batch or a single full-scan fallback. No partial
        result is returned on failure; concurrent changes can be visible between
        batches. Supported predicates match those accepted by continuous views.
        """
        from ._source_query import reconcile

        return await reconcile(self, keys, predicate, max_entries, max_bytes)

    async def entries_ordered(
        self,
        predicate: Filter | None = None,
        compare: Callable[[MapEntry[K, V], MapEntry[K, V]], int] | None = None,
        *,
        max_entries: int,
        max_bytes: int,
    ) -> tuple[MapEntry[K, V], ...]:
        """Order one complete source query locally after clean completion.

        The optional synchronous comparison returns a signed integer and receives
        detached entries. Ties, or a missing comparison, use serialized key order.
        Capacity errors, callback errors and cancellation discard all staged rows.
        This result is not a distributed snapshot or an anchored page.
        """
        from ._source_query import ordered

        return await ordered(self, predicate, compare, max_entries, max_bytes)

    async def entries_by(
        self,
        order_by: ValueExtractor[Any, Any],
        predicate: Filter | None = None,
        *,
        reverse: bool = False,
        max_entries: int,
        max_bytes: int,
    ) -> tuple[MapEntry[K, V], ...]:
        """Order a complete query by key, whole value or a direct public field.

        Signed integer and string values use Java scalar ordering. Nulls sort
        first ascending and last descending; ties always use ascending serialized
        keys. Both capacities are positive and one deadline covers query and sort.
        """
        from ._source_query import ordered

        if order_by is None:
            raise TypeError("Expected a local ordering extractor")
        return await ordered(self, predicate, None, max_entries, max_bytes, order_by=order_by, reverse=reverse)

    async def _view_write(
        self, key: K, action: EntryProcessor[Any] | _TimedValue, expiry: int, guard: Callable[[], None]
    ) -> Any:
        """Submit one view mutation. Extend checks the guard after waiting for its connection."""
        guard()
        if isinstance(action, _TimedValue):
            await cast(Any, self).put(key, action, ttl=expiry)
            return True
        return await self.invoke(key, action)

    async def _view_invoke_all(
        self,
        processor: EntryProcessor[R],
        keys: tuple[K, ...] | None,
        predicate: Filter | None,
        guard: Callable[[], None],
    ) -> AsyncIterator[MapEntry[K, R]]:
        guard()
        return await self.invoke_all(processor, keys=keys, filter=predicate)

    async def _view_extract(self, processor: ExtractorProcessor[E], predicate: Filter) -> QueryIterator[MapEntry[K, E]]:
        """Read-only processor stream. Do not purge near readers as a mutating invoke_all would."""
        raise OperationNotSupportedError("Extracted views require a gRPC cache")

    async def _view_entries(self, filter: Filter) -> QueryIterator[MapEntry[K, V]]:
        """Keep the original value frames for exact comparisons and detached local changes."""
        raise OperationNotSupportedError("Continuous views require a gRPC cache")

    async def _view_key_frames(self, predicate: Filter) -> QueryIterator[bytes]:
        """Keep the original key bytes for strict identity checks during view reconciliation."""
        raise OperationNotSupportedError("Key views require a gRPC cache")

    @property
    @abc.abstractmethod
    def name(self) -> str:
        """Returns the logical name of this NamedMap"""

    @property
    @abc.abstractmethod
    def session(self) -> Session:
        """Returns the Session associated with this NamedMap"""

    @property
    @abc.abstractmethod
    def options(self) -> Optional[CacheOptions]:
        """Returns the CacheOptions associated with this NamedMap"""

    @property
    def near_cache_stats(self) -> Optional[CacheStats]:
        """
        Returns the CacheStats of the near cache, if one has been configured.
        """
        return None

    @abc.abstractmethod
    def on(self, event: MapLifecycleEvent, callback: Callable[[str], None]) -> None:
        """
        Add a callback that will be invoked when the specified MapLifecycleEvent is raised.
        :param event:     the MapLifecycleEvent to listen for
        :param callback:  the callback that will be invoked when the event occurs
        """

    @property
    @abc.abstractmethod
    def destroyed(self) -> bool:
        pass

    @property
    @abc.abstractmethod
    def released(self) -> bool:
        pass

    @property
    def active(self) -> bool:
        return not self.released and not self.destroyed

    @abc.abstractmethod
    async def add_map_listener(
        self, listener: MapListener[K, V], listener_for: Optional[K | Filter] = None, lite: bool = False
    ) -> None:
        """
        Add a MapListener that will receive events (inserts, updates, deletes) that occur
        against the map, with the key, old-value and new-value included.

        Wait for acknowledgement before returning. Events can arrive before the
        acknowledgement, including an initial value for a priming listener. Equivalent
        filters share a registration. A lite listener may receive full values if
        another listener requests them.

        :param listener:      the MapListener to register
        :param listener_for:  the optional key that identifies the entry for which to raise events or a Filter
         that will be passed MapEvent objects to select from; a MapEvent will be delivered to the listener only if the
         filter evaluates to `True` for that MapEvent. `None` is equivalent to a Filter that always returns `True`
        :param lite:          optionally pass `True` to indicate that the MapEvent objects do not have to include the
         old or new values in order to allow optimizations
        :raises ValueError: if `listener` is `None`
        """

    @abc.abstractmethod
    async def remove_map_listener(self, listener: MapListener[K, V], listener_for: Optional[K | Filter] = None) -> None:
        """
        Remove a standard map listener that previously registered to receive events.
        Wait for acknowledgement of any change to the server registration. Removing
        a listener that is no longer registered is a no-op.

        :param listener:      the MapListener to be removed
        :param listener_for:  the key or filter, if any, passed to a previous addMapListener invocation
        :raises ValueError: if `listener` is `None`
        """

    @abc.abstractmethod
    async def get(self, key: K) -> Optional[V]:
        """
        Returns the value to which this cache maps the specified key.

        :param key: the key whose associated value is to be returned

        :Example:

         >>> import asyncio
         >>> from typing import Any, AsyncGenerator, Optional, TypeVar
         >>> from coherence import NamedCache, Session
         >>> K = TypeVar("K")
         >>> V = TypeVar("V")
         >>> R = TypeVar("R")
         >>> session: Session = Session(None)
         >>> cache: NamedCache[Any, Any] = await session.get_cache("test")
         >>> k: str = "one"
         >>> v: str = "only-one"
         >>> await cache.put(k, v)
         >>> r = await cache.get(k)
         >>> print(r)
         only-one

        """

    async def lookup(self, key: K) -> ReadResult[V]:
        """Read presence and value in one operation. A stored null is present."""
        missing = cast(V, object())
        value = await self.get_or_default(key, missing)
        return ReadResult(value is not missing, None if value is missing else value)

    @abc.abstractmethod
    async def get_or_default(self, key: K, default_value: Optional[V] = None) -> Optional[V]:
        """
        Returns the value to which the specified key is mapped, or the specified `defaultValue`
        if this map contains no mapping for the key.

        :param key: the key whose associated value is to be returned
        :param default_value: defaultValue if this map contains no mapping for the key.
        :return: value for the key in the map or the `defaultValue`
        """

    @abc.abstractmethod
    async def get_all(self, keys: set[K]) -> AsyncIterator[MapEntry[K, V]]:
        """
        Get all the specified keys if they are in the map. For each key that is in the map,
        that key and its corresponding value will be placed in the map that is returned by
        this method. The absence of a key in the returned map indicates that it was not in the cache,
        which may imply (for caches that can load behind the scenes) that the requested data
        could not be loaded.

        :param keys: an Iterable of keys that may be in this map
        :return: an AsyncIterator of MapEntry instances for the specified keys passed in `keys`
        """

    @abc.abstractmethod
    async def put(self, key: K, value: V) -> Optional[V]:
        """
        Associates the specified value with the specified key in this map. If the
        map previously contained a mapping for this key, the old value is replaced.

        :param key: the key with which the specified value is to be associated
        :param value: the value to be associated with the specified key
        :return: the previous value associated with the specified key, or `None`
         if there was no mapping for key. A `None` return can also indicate
         that the map previously associated `None` with the specified key
         if the implementation supports `None` values
        """

    @abc.abstractmethod
    async def put_if_absent(self, key: K, value: V) -> Optional[V]:
        """
        If the specified key is not already associated with a value (or is mapped to `None`) associates
        it with the given value and returns `None`, else returns the current value.

        :param key: the key with which the specified value is to be associated
        :param value: the value to be associated with the specified key
        :return: the previous value associated with the specified key, or `None` if there was no mapping for key. A
         `None` return can also indicate that the map previously associated `None` with the specified key
         if the implementation supports `None` values

        """

    @abc.abstractmethod
    async def put_all(self, map: dict[K, V], ttl: Optional[int] = None) -> None:
        """
        Copies all mappings from the specified map to this map

        :param map: the map to copy from
        :param ttl: the time to live for the map entries. Nonzero bulk expiry on v1 requires qualification.
        :raises ValueError: if a nonzero TTL is requested on an unqualified v1 proxy.
        """

    @abc.abstractmethod
    async def clear(self) -> None:
        """
        Clears all the mappings in the 'NamedMap'.

        """

    @abc.abstractmethod
    async def destroy(self) -> None:
        """
        Release and destroy this cache.

        Warning: This method is used to completely destroy the specified cache
        across the cluster. All references in the entire cluster to this cache
        will be invalidated, the cached data will be cleared, and all resources
        will be released.
        """

    @abc.abstractmethod
    async def release(self) -> None:
        """
        Release local resources associated with instance.

        """

    @abc.abstractmethod
    async def truncate(self) -> None:
        """
        Truncates the cache.  Unlike :func:`coherence.client.NamedMap.clear()`, this function does not generate an
        event for each removed entry.

        """

    @abc.abstractmethod
    async def remove(self, key: K) -> Optional[V]:
        """
        Removes the mapping for a key from this map if it is present.

        :param key: key whose mapping is to be removed from the map
        :return: the previous value associated with key, or `None` if there was no mapping for key
        """

    @abc.abstractmethod
    async def remove_mapping(self, key: K, value: V) -> bool:
        """
        Removes the entry for the specified key only if it is currently mapped to the specified value.

        :param key: key with which the specified value is associated
        :param value: expected to be associated with the specified key
        :return: resolving to true if the value was removed
        """

    @abc.abstractmethod
    async def replace(self, key: K, value: V) -> Optional[V]:
        """
        Replaces the entry for the specified key only if currently mapped to the specified value.

        :param key: key whose associated value is to be replaced
        :param value: value expected to be associated with the specified key
        :return: resolving to the previous value associated with the specified key, or `None` if there was no mapping
         for the key. (A `None` return can also indicate that the map previously associated `None` with the key
         if the implementation supports `None` values.)
        """

    @abc.abstractmethod
    async def replace_mapping(self, key: K, old_value: V, new_value: V) -> bool:
        """
        Replaces the entry for the specified key only if currently mapped to the specified value.

        :param key:         key whose associated value is to be removed
        :param old_value:   value expected to be associated with the specified key
        :param new_value:   value to be associated with the specified key
        :return: resolving to `true` if the value was replaced
        """

    @abc.abstractmethod
    async def contains_entry(self, key: K, value: V) -> bool:
        """Ask the server whether this key is currently mapped to this value.

        A missing key returns False even when testing for a null value.
        This operation bypasses any local near cache.
        """

    @abc.abstractmethod
    async def contains_key(self, key: K) -> bool:
        """
        Returns `true` if the specified key is mapped a value within the cache.

        :param key: the key whose presence in this cache is to be tested
        :return: resolving to `true` if the key is mapped to a value, or `false` if it does not
        """

    @abc.abstractmethod
    async def contains_value(self, value: V) -> bool:
        """
        Returns `true` if the specified value is mapped to some key.

        :param value: the value expected to be associated with some key
        :return: resolving to `true` if a mapping exists, or `false` if it does not
        """

    @abc.abstractmethod
    async def is_empty(self) -> bool:
        """
        Returns `true` if this map contains no key-value mappings.

        :return: `true` if this map contains no key-value mappings.
        """

    @abc.abstractmethod
    async def is_ready(self) -> bool:
        """
        Returns `true` if this map is ready to be used.
        An example of when this method would return `false` would be where a
        partitioned cache service that owns this cache has no storage-enabled
        members.

        :return: `true` if this map is ready to be used.
        """

    @abc.abstractmethod
    async def size(self) -> int:
        """
        Signifies the number of key-value mappings in this map.

        :return: the number of key-value mappings in this map
        """

    @abc.abstractmethod
    async def invoke(self, key: K, processor: EntryProcessor[R]) -> Optional[R]:
        """
        Invoke the passed EntryProcessor against the Entry specified by the
        passed key, returning the result of the invocation.

        :param key: the key to process - it is not required to exist within the Map
        :param processor: the EntryProcessor to use to process the specified key
        :return: the result of the invocation as returned from the EntryProcessor
        """

    @abc.abstractmethod
    async def invoke_all(
        self,
        processor: EntryProcessor[R],
        keys: Optional[set[K] | tuple[K, ...]] = None,
        filter: Optional[Filter] = None,
    ) -> AsyncIterator[MapEntry[K, R]]:
        """
        Invoke the passed EntryProcessor against the set of entries that are selected by the given Filter,
        returning the result of the invocation for each.

        Unless specified otherwise, implementations will perform this operation in two steps:
            1. use the filter to retrieve a matching entry set
            2. apply the agent to every filtered entry.

        This algorithm assumes that the agent's processing does not affect the result of the specified filter
        evaluation, since the filtering and processing could be performed in parallel on different threads. If this
        assumption does not hold, the processor logic has to be idempotent, or at least re-evaluate the filter. This
        could be easily accomplished by wrapping the processor with the ConditionalProcessor.

        :param processor: the EntryProcessor to use to process the specified keys
        :param keys: explicit keys to process, including absent keys. An empty set processes nothing.
         Omit both keys and filter to process all entries.
        :param filter: a Filter that results in the set of keys to be processed
        :return: an AsyncIterator of MapEntry instances containing the results of invoking the EntryProcessor against
         each of the specified keys
        """

    @abc.abstractmethod
    async def aggregate(
        self, aggregator: EntryAggregator[R], keys: Optional[set[K]] = None, filter: Optional[Filter] = None
    ) -> Optional[R]:
        """
        Perform an aggregating operation against the entries specified by the passed keys.

        :param aggregator: the EntryAggregator that is used to aggregate across the specified entries of this Map
        :param keys: explicit keys to aggregate. An empty set requests the aggregator's empty-input result.
         Omit both keys and filter to aggregate all entries.
        :param filter: the Filter that is used to select entries within this Map to aggregate across
        :return: the result of the invocation as returned from the EntryProcessor
        """

    def ordered_pages(
        self,
        page_size: int,
        *,
        target: Literal["key", "value", "entry"],
        filter: Filter | None = None,
        comparator: Comparator | None = None,
        descending: bool = False,
        byte_limit: int = 1 << 20,
        timeout_millis: int = 10000,
    ) -> OrderedQueryPages[K, V]:
        """Freeze a filtered, forward-only query returning pages of entries.

        Requires gRPC v1, CacheService 3 and capable storage owners. Key and
        value order default to Java natural order. Entry order requires a
        comparator. Ties always use ascending storage binary key order.
        Use an async context manager to release the cursor on early exit.
        """
        if not isinstance(self, NamedCacheClientV1):
            raise OperationNotSupportedError("Ordered pages require gRPC v1")
        _check_cache_active(self)
        if self.session.closed:
            raise RuntimeError("Session closed")
        return OrderedQueryPages(self, page_size, target, filter, comparator, descending, byte_limit, timeout_millis)

    async def entry_pages(
        self, page_size: int, filter: Filter | None = None, comparator: Comparator | None = None
    ) -> QueryIterator[list[MapEntry[K, V]]]:
        """Batch matching entries from a single query. Close the iterator when stopping early."""
        return _Batches(_size(page_size), await self.entries(filter, comparator))

    def entry_pager(
        self, page_size: int, filter: Filter | None = None, comparator: Comparator | None = None
    ) -> QueryPager[MapEntry[K, V]]:
        """Navigate entries by page number. gRPC requires Coherence fixes #228 and #248."""
        return QueryPager(self.entries, page_size, filter, comparator)

    async def key_pages(self, page_size: int, filter: Filter | None = None) -> QueryIterator[list[K]]:
        """Batch matching keys from a single query. Close the iterator when stopping early."""
        return _Batches(_size(page_size), await self.keys(filter))

    def key_pager(self, page_size: int, filter: Filter | None = None) -> QueryPager[K]:
        """Navigate keys by page number. gRPC requires Coherence fixes #228 and #248."""
        return QueryPager(lambda f, _: self.keys(f), page_size, filter, None)

    async def value_pages(
        self, page_size: int, filter: Filter | None = None, comparator: Comparator | None = None
    ) -> QueryIterator[list[V]]:
        """Batch matching values from a single query. Close the iterator when stopping early."""
        return _Batches(_size(page_size), await self.values(filter, comparator))

    def value_pager(
        self, page_size: int, filter: Filter | None = None, comparator: Comparator | None = None
    ) -> QueryPager[V]:
        """Navigate values by page number. gRPC requires Coherence fixes #228 and #248."""
        return QueryPager(self.values, page_size, filter, comparator)

    @abc.abstractmethod
    async def values(
        self, filter: Optional[Filter] = None, comparator: Optional[Comparator] = None, by_page: bool = False
    ) -> QueryIterator[V]:
        """
        Stream matching values in the order returned by the server, including duplicates.

        :param filter: select matching entries. Use ``Filters.always()`` to order all values.
        :param comparator: request server-side ordering. Requires a filter. Without a comparator
         no ordering is guaranteed.
        :param by_page: return values in pages when both filter and comparator are omitted.
        :return: an async iterator over matching values
        """

    @abc.abstractmethod
    async def keys(self, filter: Optional[Filter] = None, by_page: bool = False) -> QueryIterator[K]:
        """
        Return a set view of the keys contained in this map for entries that satisfy the criteria expressed by the
        filter.

        :param filter: the Filter object representing the criteria that the entries of this map should satisfy
        :param by_page: returns the keys in pages (transparently to the caller).  This option is only valid
         if no filter is provided.
        :return: an AsyncIterator of keys for entries that satisfy the specified criteria
        """

    @abc.abstractmethod
    async def entries(
        self, filter: Optional[Filter] = None, comparator: Optional[Comparator] = None, by_page: bool = False
    ) -> QueryIterator[MapEntry[K, V]]:
        """
        Stream matching entries in the order returned by the server.

        :param filter: select matching entries. Use ``Filters.always()`` to order all entries.
        :param comparator: request server-side ordering by value. Requires a filter. Without a
         comparator no ordering is guaranteed.
        :param by_page: return entries in pages when both filter and comparator are omitted.
        :return: an async iterator over matching :class:`coherence.client.MapEntry` instances
        """

    @abc.abstractmethod
    async def add_index(
        self, extractor: ValueExtractor[T, E], ordered: bool = False, comparator: Optional[Comparator] = None
    ) -> None:
        """
        Add an index to this map.

        :param extractor: The :class:`coherence.extractor.ValueExtractor` object that is used to extract
                   an indexable Object from a value stored in the
                   indexed Map. Must not be 'None'.
        :param ordered: set to ``True`` to build an ordered index.
        :param comparator: order the extracted index values. An ordered index uses natural
         ordering when the comparator is omitted.
        """

    @abc.abstractmethod
    async def remove_index(self, extractor: ValueExtractor[T, E]) -> None:
        """
        Removes an index on this `NamedMap`.

        :param extractor: The :class:`coherence.extractor.ValueExtractor` object that is used to extract
                  an indexable Object from a value stored in the
                  indexed Map. Must not be 'None'.

        """


class NamedCache(NamedMap[K, V]):
    # noinspection PyUnresolvedReferences
    """
    A Map-based data-structure that manages entries across one or more processes. Entries are typically managed in
    memory, and are often comprised of data that is also stored in an external system, for example, a database,
    or data that has been assembled or calculated at some significant cost.  Such entries are referred to as being
    `cached`.

    :param K:  the type of the map entry keys
    :param V:  the type of the map entry values
    """

    @abc.abstractmethod
    async def put(self, key: K, value: V, ttl: Optional[int] = None) -> Optional[V]:
        """
        Associates the specified value with the specified key in this map. If the map previously contained a mapping
        for this key, the old value is replaced.

        :param key: the key with which the specified value is to be associated
        :param value: the value to be associated with the specified key
        :param ttl: the expiry time in millis (optional).  If not specified, it will default to the default
          ttl defined in the cache options provided when the cache was obtained
        :return: resolving to the previous value associated with specified key, or `None` if there was no mapping for
         key. A `None` return can also indicate that the map previously associated `None` with the specified key
         if the implementation supports `None` values

        """

    @abc.abstractmethod
    async def put_if_absent(self, key: K, value: V, ttl: Optional[int] = None) -> Optional[V]:
        """
        If the specified key is not already associated with a value (or is mapped to null) associates it with the
        given value and returns `None`, else returns the current value.

        :param key: the key with which the specified value is to be associated
        :param value: the value to be associated with the specified key
        :param ttl: the expiry time in millis (optional).  If not specified, it will default to the default
          ttl defined in the cache options provided when the cache was obtained.
        :raises ValueError: on unqualified gRPC v1 proxies if the explicit or inherited TTL is nonzero.
          Pass zero to use the server's default expiry.
        :return: resolving to the previous value associated with specified key, or `None` if there was no mapping for
         key. A `None` return can also indicate that the map previously associated `None` with the specified key
         if the implementation supports `None` values

        """


class EncodedCache(Generic[K]):
    """POF-only value forwarding on an existing cache. Keys retain their normal serializer.

    Reads use only an explicitly encoded near cache. Writes fence local entries and require that no
    full listener or view on this handle is consuming typed values. The parent
    cache owns the connection, scope, lifecycle and subscription recovery.
    """

    def __init__(self, cache: NamedCacheClient[K, Any] | NamedCacheClientV1[K, Any]):
        if cache._serializer.format != "pof":
            raise OperationNotSupportedError("Encoded values require a POF session")
        self._cache = cache
        self._serializer = _FrameSerializer(cache._serializer)
        near = cache._near_cache
        self._front: NearCache[K, PofFrame] | None = near if near is not None and near.options.encoded else None
        self._v0 = RequestFactory(cache.name, cache.session.scope, self._serializer)

    def read_bundler(self, *, max_size: int, delay_millis: int) -> ReadBundler[K, PofFrame]:
        """Bundle remote reads and return the original POF value frames."""
        return ReadBundler(self._cache, self._serializer, max_size, delay_millis)

    def write_bundler(self, *, max_size: int, delay_millis: int) -> WriteBundler[K, PofFrame]:
        """Bundle writes of original POF frames or removals without prior values."""
        return WriteBundler(self._cache, self._serializer, max_size, delay_millis)

    def _v1(self, cache: NamedCacheClientV1[K, Any]) -> RequestFactoryV1:
        # Use the cache ID negotiated by the most recent successful restore.
        return RequestFactoryV1(
            cache.name,
            cache.cache_id,
            cache.session.scope,
            self._serializer,
            cache._events_manager._timeout,
            expiry=lambda: cache.cache_service_info,
        )

    async def near(self, options: NearCacheOptions | None = None) -> NearReader[K, PofFrame]:
        """Open an independent reader that owns POF value frames. Invalidation is the default."""
        reader = NearReader(
            self._cache, options, self._serializer, self._get_remote, self._get_all_remote, encoded=True
        )
        return await reader._start()

    async def get(self, key: K) -> PofFrame | None:
        """Return the stored frame, including a POF null, or None for a missing entry."""
        cache = self._cache
        token = cache._near_token()
        await _wait_for_cache(cache)
        if self._front is None:
            return await self._get_remote(key)
        async with asyncio.timeout(cache._events_manager._timeout()):
            return await self._front.read(
                key, lambda: token is not None and token == cache._near_token(), lambda: self._get_remote(key)
            )

    async def _get_remote(self, key: K, default: PofFrame | None = None) -> PofFrame | None:
        cache = self._cache
        if not cache.active or cache.session.closed:
            raise RuntimeError("Cache released during encoded read")
        if isinstance(cache, NamedCacheClientV1):
            request: UnaryDispatcher[PofFrame | None] = self._v1(cache).get_request(key, default)
            await request.dispatch(cache._stream_handler)
            return request.result()
        reply = await cache._client_stub.get(self._v0.get_request(key))
        return PofFrame(reply.value) if reply.present else default

    async def get_all(self, keys: set[K]) -> AsyncIterator[MapEntry[K, PofFrame]]:
        """Stream present entries with typed keys and owned frames. Missing keys are omitted."""
        cache = self._cache
        token = cache._near_token()
        await _wait_for_cache(cache)
        if self._front is None:
            return await self._get_all_remote(keys)
        async with asyncio.timeout(cache._events_manager._timeout()):
            return await self._front.read_all(
                keys, lambda: token is not None and token == cache._near_token(), self._get_all_remote
            )

    async def _get_all_remote(self, keys: set[K]) -> AsyncIterator[MapEntry[K, PofFrame]]:
        cache = self._cache
        if not cache.active or cache.session.closed:
            raise RuntimeError("Cache released during encoded bulk read")
        if isinstance(cache, NamedCacheClientV1):
            request: StreamingDispatcher[MapEntry[K, PofFrame]] = self._v1(cache).get_all_request(keys)
            await request.dispatch(cache._stream_handler)
            return request
        stream = cache._client_stub.getAll(self._v0.get_all_request(keys))
        return _Stream(self._serializer, stream, _entry_producer)

    async def _before_write(self) -> None:
        await _wait_for_cache(self._cache)
        if self._cache._events_manager._has_full_listener():
            raise OperationNotSupportedError("Use a separate handle without full listeners for encoded POF writes")

    async def put(self, key: K, value: PofFrame, ttl: int | None = None) -> PofFrame | None:
        """Return the proxy's previous frame, or None when the previous field is empty."""
        await self._before_write()
        cache = self._cache
        expiry = cache._default_expiry if ttl is None else ttl
        if isinstance(cache, NamedCacheClientV1):
            request: UnaryDispatcher[PofFrame | None] = self._v1(cache).put_request(key, value, expiry)
            with _CacheMutation.for_frames(cache, self._v1(cache)._write_keys(request)):
                await request.dispatch(cache._stream_handler)
                return request.result()
        put = self._v0.put_request(key, value, expiry)
        with _CacheMutation.for_frames(cache, (put.key,)):
            reply = await cache._client_stub.put(put)
            return PofFrame(reply.value) if reply.value else None

    async def put_if_absent(self, key: K, value: PofFrame, ttl: int | None = None) -> PofFrame | None:
        """Insert a frame when absent or mapped to null, returning the previous frame when supplied."""
        await self._before_write()
        cache = self._cache
        expiry = cache._default_expiry if ttl is None else ttl
        if isinstance(cache, NamedCacheClientV1):
            request: UnaryDispatcher[PofFrame | None] = self._v1(cache).put_if_absent_request(key, value, expiry)
            with _CacheMutation.for_frames(cache, self._v1(cache)._write_keys(request)):
                await request.dispatch(cache._stream_handler)
                return request.result()
        _legacy_expiry(cache, expiry, CacheOperation.CONDITIONAL_EXPIRY)
        put = self._v0.put_if_absent_request(key, value, expiry)
        with _CacheMutation.for_frames(cache, (put.key,)):
            reply = await cache._client_stub.putIfAbsent(put)
            return PofFrame(reply.value) if reply.value else None

    async def put_all(self, entries: dict[K, PofFrame], ttl: int = 0) -> None:
        """Write a batch without previous values. Nonzero v1 expiry requires explicit qualification."""
        await self._before_write()
        cache = self._cache
        if isinstance(cache, NamedCacheClientV1):
            request = self._v1(cache).put_all_request(entries, ttl)
            with _CacheMutation.for_frames(cache, self._v1(cache)._write_keys(request)):
                await request.dispatch(cache._stream_handler)
        else:
            _legacy_expiry(cache, ttl, CacheOperation.BULK_EXPIRY)
            put = self._v0.put_all_request(entries, ttl)
            with _CacheMutation.for_frames(cache, (row.key for row in put.entry)):
                await cache._client_stub.putAll(put)


class _NearCacheClient(NamedCache[K, V]):
    """Shared front and listener lifecycle for both gRPC protocols."""

    _serializer: Serializer
    _session: Session
    _emitter: EventEmitter
    _internal_emitter: EventEmitter
    _released: bool
    _destroyed: bool

    _default_expiry: int

    def _init_near_cache(self, cache_options: Optional[CacheOptions], *, legacy_v0: bool) -> None:
        near_options = cache_options.near_cache_options if cache_options is not None else None
        if legacy_v0 and near_options is not None and near_options.mode == "update":
            near_options = None
        # A single listener, byte budget and set of write fences serve the selected
        # read API. Typed serialization cannot reproduce every original POF frame.
        codec = _FrameSerializer(self._serializer) if near_options and near_options.encoded else self._serializer
        self._near_cache: Optional[NearCache[K, V]] = (
            NearCache(self.name, near_options, codec) if near_options is not None else None
        )
        self._bundlers: WeakSet[ReadBundler[K, Any] | WriteBundler[K, Any]] = WeakSet()
        self._readers = _ReaderGroup()
        self._near_generation = 0
        self._near_cache_listener: Optional[MapListener[K, V]] = None

        if self._near_cache is not None:
            self._events_manager._gap_handlers.add(self._invalidate_near_cache)

    def _invalidate_near_cache(self) -> None:
        if self._near_cache is not None:
            self._near_generation += 1
            self._near_cache._invalidate()

    def _stop_readers(self) -> None:
        for bundler in tuple(self._bundlers):
            bundler._retire()
        for reader in tuple(self._readers.active):
            reader._retire()
        if self._near_cache is not None:
            self._near_cache_listener = None
            self._events_manager._gap_handlers.discard(self._invalidate_near_cache)
            self._invalidate_near_cache()

    def _near_token(self) -> int | None:
        # A token covers the whole front. Truncate can retire it without a stream change.
        if self._near_cache is None or self._near_cache.disabled or self._near_cache_listener is None:
            return None
        if self._events_manager._lite_gap or not self._events_manager._ready.is_set():
            return None
        return self._near_generation

    async def _post_create(self) -> None:
        near = self._near_cache
        if near is not None:
            # setup event listener
            async def callback(event: MapEvent[K, V]) -> None:
                try:
                    identity = near.event_identity(event._key_bytes)
                except Exception:
                    near.disabled = True
                    self._invalidate_near_cache()
                    COH_LOG.exception("Near cache disabled after an unreadable listener key")
                    return
                near.revoke(identity)
                if near.options.mode == "refresh":
                    if (
                        event.type != MapEventType.ENTRY_UPDATED
                        or event.priming
                        or event._transformed
                        or event.expired
                        or self._near_token() is None
                    ):
                        near.evict(identity)
                    else:
                        await near.refresh(identity, event._new_value_bytes)
                elif near.options.mode != "update" or event.type == MapEventType.ENTRY_DELETED:
                    # A public full subscription can share this route. Ignore its values.
                    near.evict(identity)
                elif await near.contains_key(identity):
                    value = event.new
                    if value is None:
                        near.evict(identity)
                    else:
                        await near.put(identity, value)

            listener = _InternalListener[K, V](synchronous=True)
            listener.on_any(callback)
            listener._frames_only = near.options.encoded
            listener._on_lite_gap = self._invalidate_near_cache
            if near.options.mode in ("present", "auto"):
                near.listen_present(self._events_manager, listener)
            else:
                await self.add_map_listener(listener, lite=near.options.mode not in ("update", "refresh"))
            if not near.disabled:
                self._near_cache_listener = listener

    def _setup_event_handlers(self) -> None:
        """
        Setup handlers to notify cache-level handlers of events.
        """
        emitter: EventEmitter = self._emitter
        internal_emitter: EventEmitter = self._internal_emitter
        this = self
        cache_name = self.name

        # noinspection PyProtectedMember
        def on_destroyed(name: str) -> None:
            if name == cache_name and not this.destroyed:
                this._stop_readers()
                this._events_manager._close()
                this._destroyed = True
                emitter.emit(MapLifecycleEvent.DESTROYED.value, name)

        def on_released(name: str) -> None:
            if name == cache_name and not this.released:
                this._stop_readers()
                this._events_manager._close()
                this._released = True
                emitter.emit(MapLifecycleEvent.RELEASED.value, name)

        def on_truncated(name: str) -> None:
            if name == cache_name:
                this._invalidate_near_cache()
                for reader in this._readers.active:
                    reader._reset()
                emitter.emit(MapLifecycleEvent.TRUNCATED.value, name)

        internal_emitter.on(MapLifecycleEvent.DESTROYED.value, on_destroyed)
        internal_emitter.on(MapLifecycleEvent.RELEASED.value, on_released)
        internal_emitter.on(MapLifecycleEvent.TRUNCATED.value, on_truncated)

    @property
    def near_cache_stats(self) -> Optional[CacheStats]:
        near_cache = self._near_cache
        return None if near_cache is None else near_cache.stats

    @abc.abstractmethod
    async def _get_remote(self, key: K, default: Optional[V]) -> Optional[V]: ...

    @abc.abstractmethod
    async def _get_all_remote(self, keys: set[K]) -> AsyncIterator[MapEntry[K, V]]: ...

    @abc.abstractmethod
    async def _contains_remote(self, key: K) -> bool: ...

    async def lookup(self, key: K) -> ReadResult[V]:
        """Read from the service even when a legacy near cache conflates null with absence."""
        await _wait_for_cache(self)
        missing = cast(V, object())
        value = await self._get_remote(key, missing)
        return ReadResult(value is not missing, None if value is missing else value)

    async def get(self, key: K) -> Optional[V]:
        return await self.get_or_default(key)

    async def get_or_default(self, key: K, default_value: Optional[V] = None) -> Optional[V]:
        token = self._near_token()
        await _wait_for_cache(self)
        near = self._near_cache
        if near is None or near.options.encoded:
            return await self._get_remote(key, default_value)

        # Invalidate mode distinguishes a present null from absence. Preserve
        # the legacy update mode's default for either result.
        missing = cast(V, object()) if near.options.mode != "update" else None

        async def fetch() -> V | PofFrame | None:
            if not self.active or self._session.closed:
                raise RuntimeError("Cache released during read")
            if near.options.mode == "refresh":
                # Retain the exact received frame, even if re-encoding a
                # decoded value would change its representation.
                frame = await self.encoded()._get_remote(key)
                return missing if frame is None else frame
            return await self._get_remote(key, missing)

        async with asyncio.timeout(self._events_manager._timeout()):
            value = await near.read(
                key, lambda: token is not None and token == self._near_token(), fetch, missing=missing
            )
            return default_value if value is missing else value

    async def get_all(self, keys: set[K]) -> AsyncIterator[MapEntry[K, V]]:
        token = self._near_token()
        await _wait_for_cache(self)
        near = self._near_cache
        if near is None or near.options.encoded:
            return await self._get_all_remote(keys)

        async def fetch(missing: set[K]) -> AsyncIterator[MapEntry[K, V] | MapEntry[K, PofFrame]]:
            if not self.active or self._session.closed:
                raise RuntimeError("Cache released during bulk read")
            if near.options.mode == "refresh":
                return await self.encoded()._get_all_remote(missing)
            return await self._get_all_remote(missing)

        async with asyncio.timeout(self._events_manager._timeout()):
            return await near.read_all(keys, lambda: token is not None and token == self._near_token(), fetch)

    async def contains_key(self, key: K) -> bool:
        token = self._near_token()
        await _wait_for_cache(self)
        near = self._near_cache
        if (
            near is not None
            and not near.options.encoded
            and await near.positive(key, token is not None and token == self._near_token())
        ):
            return True
        return await self._contains_remote(key)


class NamedCacheClient(_NearCacheClient[K, V]):
    def __init__(
        self, cache_name: str, session: Session, serializer: Serializer, cache_options: Optional[CacheOptions] = None
    ) -> None:
        self._cache_name: str = cache_name
        self._serializer: Serializer = serializer
        self._client_stub: NamedCacheServiceStub = NamedCacheServiceStub(session.channel)
        self._request_factory: RequestFactory = RequestFactory(cache_name, session.scope, serializer)
        self._emitter: EventEmitter = EventEmitter()
        self._internal_emitter: EventEmitter = EventEmitter()
        self._destroyed: bool = False
        self._released: bool = False
        self._session: Session = session
        self._cache_options: Optional[CacheOptions] = cache_options
        self._default_expiry: int = cache_options.default_expiry if cache_options is not None else 0

        self._events_manager: _MapEventsManagerV0[K, V] = _MapEventsManagerV0(
            self, session, self._client_stub, serializer, self._internal_emitter
        )
        self._init_near_cache(cache_options, legacy_v0=True)
        self._setup_event_handlers()

    @property
    def name(self) -> str:
        return self._cache_name

    @property
    def session(self) -> Session:
        return self._session

    @property
    def destroyed(self) -> bool:
        return self._destroyed

    @property
    def released(self) -> bool:
        return self._released

    @property
    def options(self) -> Optional[CacheOptions]:
        return self._cache_options

    @_pre_call_cache
    def on(self, event: MapLifecycleEvent, callback: Callable[[str], None]) -> None:
        self._emitter.on(str(event.value), callback)

    async def _get_remote(self, key: K, default: Optional[V]) -> Optional[V]:
        response = await self._client_stub.get(self._request_factory.get_request(key))
        if not response.present:
            return default
        return self._request_factory.serializer.deserialize(response.value)

    async def _get_all_remote(self, keys: set[K]) -> AsyncIterator[MapEntry[K, V]]:
        request = self._request_factory.get_all_request(keys)
        codec = self._request_factory.serializer
        return _Stream(codec, self._client_stub.getAll(request), _bulk_producer(_BulkKeys(codec, request.key)))

    @_pre_call_cache
    async def put(self, key: K, value: V, ttl: Optional[int] = None) -> Optional[V]:
        p = self._request_factory.put_request(key, value, ttl if ttl is not None else self._default_expiry)
        with _CacheMutation.for_frames(self, (p.key,)):
            v = await self._client_stub.put(p)
            return self._request_factory.serializer.deserialize(v.value) if v.value else None

    @_pre_call_cache
    async def put_if_absent(self, key: K, value: V, ttl: Optional[int] = None) -> Optional[V]:
        _legacy_expiry(self, ttl if ttl is not None else self._default_expiry, CacheOperation.CONDITIONAL_EXPIRY)
        p = self._request_factory.put_if_absent_request(key, value, ttl if ttl is not None else self._default_expiry)
        with _CacheMutation.for_frames(self, (p.key,)):
            v = await self._client_stub.putIfAbsent(p)
            return self._request_factory.serializer.deserialize(v.value) if v.value else None

    @_pre_call_cache
    async def put_all(self, map: dict[K, V], ttl: Optional[int] = 0) -> None:
        _legacy_expiry(self, ttl, CacheOperation.BULK_EXPIRY)
        p = self._request_factory.put_all_request(map, ttl)
        with _CacheMutation.for_frames(self, (row.key for row in p.entry)):
            await self._client_stub.putAll(p)

    @_pre_call_cache
    async def clear(self) -> None:
        r = self._request_factory.clear_request()
        with _CacheMutation(self, None):
            await self._client_stub.clear(r)

    async def destroy(self) -> None:
        await self.release()
        self._internal_emitter.once(MapLifecycleEvent.DESTROYED.value)
        self._internal_emitter.emit(MapLifecycleEvent.DESTROYED.value, self.name)
        r = self._request_factory.destroy_request()
        await self._client_stub.destroy(r)

    async def release(self) -> None:
        if self.active:
            self._internal_emitter.once(MapLifecycleEvent.RELEASED.value)
            self._internal_emitter.emit(MapLifecycleEvent.RELEASED.value, self.name)

    @_pre_call_cache
    async def truncate(self) -> None:
        self._internal_emitter.once(MapLifecycleEvent.TRUNCATED.value)
        r = self._request_factory.truncate_request()
        with _CacheMutation(self, None):
            await self._client_stub.truncate(r)

    @_pre_call_cache
    async def remove(self, key: K) -> Optional[V]:
        r = self._request_factory.remove_request(key)
        with _CacheMutation.for_frames(self, (r.key,)):
            v = await self._client_stub.remove(r)
            return self._request_factory.serializer.deserialize(v.value) if v.value else None

    @_pre_call_cache
    async def remove_mapping(self, key: K, value: V) -> bool:
        r = self._request_factory.remove_mapping_request(key, value)
        with _CacheMutation.for_frames(self, (r.key,)):
            v = await self._client_stub.removeMapping(r)
            return v.value

    @_pre_call_cache
    async def replace(self, key: K, value: V) -> Optional[V]:
        r = self._request_factory.replace_request(key, value)
        with _CacheMutation.for_frames(self, (r.key,)):
            v = await self._client_stub.replace(r)
            return self._request_factory.serializer.deserialize(v.value) if v.value else None

    @_pre_call_cache
    async def replace_mapping(self, key: K, old_value: V, new_value: V) -> bool:
        r = self._request_factory.replace_mapping_request(key, old_value, new_value)
        with _CacheMutation.for_frames(self, (r.key,)):
            v = await self._client_stub.replaceMapping(r)
            return v.value

    async def _contains_remote(self, key: K) -> bool:
        r = self._request_factory.contains_key_request(key)
        v = await self._client_stub.containsKey(r)
        return v.value

    @_pre_call_cache
    async def contains_entry(self, key: K, value: V) -> bool:
        request = self._request_factory.contains_entry_request(key, value)
        return (await self._client_stub.containsEntry(request)).value

    @_pre_call_cache
    async def contains_value(self, value: V) -> bool:
        r = self._request_factory.contains_value_request(value)
        v = await self._client_stub.containsValue(r)
        return v.value

    @_pre_call_cache
    async def is_empty(self) -> bool:
        r = self._request_factory.is_empty_request()
        v = await self._client_stub.isEmpty(r)
        return v.value

    @_pre_call_cache
    async def is_ready(self) -> bool:
        try:
            r = self._request_factory.is_ready_request()
            v = await self._client_stub.isReady(r)
            return v.value
        except grpc.aio._call.AioRpcError as e:
            if e.code() == grpc.StatusCode.UNIMPLEMENTED:
                raise OperationNotSupportedError(
                    "This operation is not supported by the gRPC proxy for the connected Coherence Server."
                    "Please upgrade to a version that supports this operation."
                ) from e
            raise  # Re-raise all other gRPC errors

    @_pre_call_cache
    async def size(self) -> int:
        r = self._request_factory.size_request()
        v = await self._client_stub.size(r)
        return v.value

    async def invoke(self, key: K, processor: EntryProcessor[R]) -> Optional[R]:
        r = self._request_factory.invoke_request(key, processor)
        codec = self._request_factory.serializer
        decode = processor_decoder(processor, codec)
        identities = (codec._key_identity(r.key),)
        await _wait_for_cache(self)
        with _CacheMutation(self, None, identities=identities):
            v = await self._client_stub.invoke(r)
            return decode(v.value)

    async def invoke_all(
        self,
        processor: EntryProcessor[R],
        keys: Optional[set[K] | tuple[K, ...]] = None,
        filter: Optional[Filter] = None,
    ) -> AsyncIterator[MapEntry[K, R]]:
        r = self._request_factory.invoke_all_request(processor, keys, filter)
        codec = self._request_factory.serializer
        decode = processor_decoder(processor, codec)
        frames = tuple(r.keys) if keys is not None else None
        identities = None if frames is None else tuple(codec._key_identity(frame) for frame in frames)
        await _wait_for_cache(self)
        if frames == ():
            # After validating the selector and processor, avoid dispatch
            # and leave all near readers untouched for an empty selection.
            return _EmptyStream()
        write = _CacheMutation(self, None, identities=identities)
        try:
            stream = self._client_stub.invokeAll(r)
            # A reader can open during the RPC even if no front was attached at dispatch.
            stream.add_done_callback(lambda call: write.finish(call.cancelled()))
        except BaseException:
            write.finish(True)
            raise
        return _Stream(codec, stream, _bulk_producer(_BulkKeys(codec, frames), processor=decode))

    async def aggregate(
        self, aggregator: EntryAggregator[R], keys: Optional[set[K]] = None, filter: Optional[Filter] = None
    ) -> Optional[R]:
        r = self._request_factory.aggregate_request(aggregator, keys, filter)
        mode = record_mode(aggregator, self._serializer.format)
        selected = filter.frames if isinstance(filter, _ViewKeys) else None
        decode = aggregate_decoder(
            r.aggregator, self._request_factory.serializer, r.keys if keys is not None else selected
        )
        await _wait_for_cache(self)
        results = await self._client_stub.aggregate(r)
        if decode is not None:
            return cast(R, decode(results.value))
        if mode is not None:
            return cast(R, decode_record(results.value, mode))
        value: Any = self._request_factory.serializer.deserialize_result(results.value)
        # for compatibility with 22.06
        if isinstance(aggregator, SumAggregator) and isinstance(value, str):
            return cast(R, float(value))
        elif isinstance(aggregator, AverageAggregator) and isinstance(value, str):
            return cast(R, float(value))
        elif isinstance(aggregator, PriorityAggregator):
            # noinspection PyTypeChecker,PyUnresolvedReferences
            pri_agg: PriorityAggregator[R] = aggregator
            if (
                isinstance(pri_agg.aggregator, AverageAggregator) or isinstance(pri_agg.aggregator, SumAggregator)
            ) and isinstance(value, str):
                return cast(R, float(value))
        # end compatibility with 22.06

        return cast(R, value)

    @_pre_call_cache
    async def values(
        self, filter: Optional[Filter] = None, comparator: Optional[Comparator] = None, by_page: bool = False
    ) -> QueryIterator[V]:
        if by_page and comparator is None and filter is None:
            return _PagedStream(self, _scalar_deserializer)
        request = self._request_factory.entries_request(filter, comparator)
        codec = self._request_factory.serializer
        frames = query_keys(codec, request.filter)
        if frames == ():
            return _EmptyStream()
        if frames is not None:
            return _Stream(codec, self._client_stub.entrySet(request), _query_producer(codec, frames, "values"))
        if isinstance(filter, (KeyAssociatedFilter, PartitionedFilter)):
            return _partition_rows(codec, self._client_stub.entrySet(request), _scalar_deserializer)
        from .messages_pb2 import ValuesRequest

        values = ValuesRequest()
        values.ParseFromString(request.SerializeToString())
        return _Stream(codec, self._client_stub.values(values), _scalar_producer)

    @_pre_call_cache
    async def _view_extract(self, processor: ExtractorProcessor[E], predicate: Filter) -> QueryIterator[MapEntry[K, E]]:
        request = self._request_factory.invoke_all_request(processor, filter=predicate, _view_query=True)
        return _Stream(self._request_factory.serializer, self._client_stub.invokeAll(request), _processor_result)

    @_pre_call_cache
    async def _view_entries(self, filter: Filter) -> QueryIterator[MapEntry[K, V]]:
        request = self._request_factory.entries_request(filter, None)
        codec = self._request_factory.serializer
        frames = query_keys(codec, request.filter)
        if frames == ():
            return _EmptyStream()
        producer = _view_entry_producer if frames is None else _query_producer(codec, frames, "entries", retain=True)
        return _Stream(codec, self._client_stub.entrySet(request), producer)

    @_pre_call_cache
    async def _view_key_frames(self, predicate: Filter) -> QueryIterator[bytes]:
        request = self._request_factory.keys_request(predicate)
        codec = self._request_factory.serializer
        frames = query_keys(codec, request.filter)
        if frames == ():
            return _EmptyStream()
        producer = _key_frame_producer if frames is None else _query_producer(codec, frames, "frames")
        return _Stream(codec, self._client_stub.keySet(request), producer)

    @_pre_call_cache
    async def keys(self, filter: Optional[Filter] = None, by_page: bool = False) -> QueryIterator[K]:
        if by_page and filter is None:
            return _PagedStream(self, _key_deserializer, True)
        else:
            r = self._request_factory.keys_request(filter)
            codec = self._request_factory.serializer
            frames = query_keys(codec, r.filter)
            if frames == ():
                return _EmptyStream()
            stream = self._client_stub.keySet(r)
            if frames is not None:
                return _Stream(codec, stream, _query_producer(codec, frames, "keys"))
            if isinstance(filter, (KeyAssociatedFilter, PartitionedFilter)):
                return _partition_rows(self._request_factory.serializer, stream, _key_deserializer, keys_only=True)

            return _Stream(self._request_factory.serializer, stream, _key_producer)

    @_pre_call_cache
    async def entries(
        self, filter: Optional[Filter] = None, comparator: Optional[Comparator] = None, by_page: bool = False
    ) -> QueryIterator[MapEntry[K, V]]:
        if by_page and comparator is None and filter is None:
            return _PagedStream(self, _entry_deserializer)
        else:
            r = self._request_factory.entries_request(filter, comparator)
            codec = self._request_factory.serializer
            frames = query_keys(codec, r.filter)
            if frames == ():
                return _EmptyStream()
            stream = self._client_stub.entrySet(r)
            if frames is not None:
                return _Stream(codec, stream, _query_producer(codec, frames, "entries"))
            if isinstance(filter, (KeyAssociatedFilter, PartitionedFilter)):
                return _partition_rows(self._request_factory.serializer, stream, _entry_deserializer)

            return _Stream(self._request_factory.serializer, stream, _entry_producer)

    from .event import MapListener

    # noinspection PyProtectedMember
    @_pre_call_cache
    async def add_map_listener(
        self, listener: MapListener[K, V], listener_for: Optional[K | Filter] = None, lite: bool = False
    ) -> None:
        if listener is None:
            raise ValueError(_SPECIFY_MAP_LISTENER)

        if listener_for is None or isinstance(listener_for, Filter):
            await self._events_manager._register_filter_listener(listener, listener_for, lite)
        else:
            await self._events_manager._register_key_listener(listener, listener_for, lite)

    # noinspection PyProtectedMember
    @_pre_call_cache
    async def remove_map_listener(self, listener: MapListener[K, V], listener_for: Optional[K | Filter] = None) -> None:
        if listener is None:
            raise ValueError(_SPECIFY_MAP_LISTENER)

        if listener_for is None or isinstance(listener_for, Filter):
            await self._events_manager._remove_filter_listener(listener, listener_for)
        else:
            await self._events_manager._remove_key_listener(listener, listener_for)

    @_pre_call_cache
    async def add_index(
        self, extractor: ValueExtractor[T, E], ordered: bool = False, comparator: Optional[Comparator] = None
    ) -> None:
        if extractor is None:
            raise ValueError(_SPECIFY_EXTRACTOR)
        r = self._request_factory.add_index_request(extractor, ordered, comparator)
        await self._client_stub.addIndex(r)

    @_pre_call_cache
    async def remove_index(self, extractor: ValueExtractor[T, E]) -> None:
        if extractor is None:
            raise ValueError(_SPECIFY_EXTRACTOR)
        r = self._request_factory.remove_index_request(extractor)
        await self._client_stub.removeIndex(r)

    def __str__(self) -> str:
        return (
            f"NamedCache(name={self.name}, session={self._session.session_id}, serializer={self._serializer},"
            f" released={self.released}, destroyed={self.destroyed})"
        )


class NamedCacheClientV1(_NearCacheClient[K, V]):

    def __init__(
        self, cache_name: str, session: Session, serializer: Serializer, cache_options: Optional[CacheOptions] = None
    ):
        self._cache_name: str = cache_name
        self._cache_id: int = 0
        self._serializer: Serializer = serializer
        self._request_factory: RequestFactoryV1 = RequestFactoryV1(
            cache_name,
            self._cache_id,
            session.scope,
            serializer,
            lambda: session.options.request_timeout_seconds,
            expiry=lambda: self.cache_service_info,
        )
        self._emitter: EventEmitter = EventEmitter()
        self._internal_emitter: EventEmitter = EventEmitter()
        self._destroyed: bool = False
        self._released: bool = False
        self._session: Session = session
        self._cache_options: Optional[CacheOptions] = cache_options
        self._default_expiry: int = cache_options.default_expiry if cache_options is not None else 0
        self._events_manager: _MapEventsManagerV1[K, V] = _MapEventsManagerV1(
            self, session, serializer, self._internal_emitter, self._request_factory
        )

        self._stream_handler: StreamHandler = StreamHandler(session, self._request_factory, self._events_manager)
        self._init_near_cache(cache_options, legacy_v0=False)
        self._ordered_pages: WeakSet[OrderedQueryPages[K, V]] = WeakSet()
        self._capability_calls: set[Any] = set()
        self._internal_emitter.on(MapLifecycleEvent.TRUNCATED.value, self._invalidate_pages)
        self._setup_event_handlers()

    def _invalidate_pages(self, name: str | None = None) -> None:
        if name is None or name == self.name:
            for pages in tuple(self._ordered_pages):
                pages._invalidate()
            for call in tuple(self._capability_calls):
                call.invalidate()

    @property
    def cache_id(self) -> int:
        return self._cache_id

    @cache_id.setter
    def cache_id(self, cache_id: int) -> None:
        self._cache_id = cache_id

    @property
    def name(self) -> str:
        return self._cache_name

    @property
    def session(self) -> Session:
        return self._session

    @property
    def options(self) -> Optional[CacheOptions]:
        return self._cache_options

    def on(self, event: MapLifecycleEvent, callback: Callable[[str], None]) -> None:
        self._emitter.on(str(event.value), callback)

    @property
    def destroyed(self) -> bool:
        return self._destroyed

    @property
    def released(self) -> bool:
        return self._released

    async def _ensure_cache(self) -> None:
        dispatcher: UnaryDispatcher[int] = self._request_factory.ensure_request(self._cache_name)
        await dispatcher.dispatch(self._stream_handler)

        self.cache_id = dispatcher.result()
        self._request_factory.cache_id = self.cache_id

    async def _get_remote(self, key: K, default: Optional[V]) -> Optional[V]:
        dispatcher: UnaryDispatcher[Optional[V]] = self._request_factory.get_request(key, default)
        await dispatcher.dispatch(self._stream_handler)
        return dispatcher.result()

    @_pre_call_cache
    async def put(self, key: K, value: V, ttl: Optional[int] = None) -> Optional[V]:
        dispatcher: UnaryDispatcher[Optional[V]] = self._request_factory.put_request(
            key, value, ttl if ttl is not None else self._default_expiry
        )
        with _CacheMutation.for_frames(self, self._request_factory._write_keys(dispatcher)):
            await dispatcher.dispatch(self._stream_handler)
            return dispatcher.result()

    @_pre_call_cache
    async def put_if_absent(self, key: K, value: V, ttl: Optional[int] = None) -> Optional[V]:
        dispatcher: UnaryDispatcher[Optional[V]] = self._request_factory.put_if_absent_request(
            key, value, ttl if ttl is not None else self._default_expiry
        )
        with _CacheMutation.for_frames(self, self._request_factory._write_keys(dispatcher)):
            await dispatcher.dispatch(self._stream_handler)
            return dispatcher.result()

    # noinspection PyProtectedMember
    @_pre_call_cache
    async def add_map_listener(
        self, listener: MapListener[K, V], listener_for: Optional[K | Filter] = None, lite: bool = False
    ) -> None:
        if listener is None:
            raise ValueError(_SPECIFY_MAP_LISTENER)

        if listener_for is None or isinstance(listener_for, Filter):
            await self._events_manager._register_filter_listener(listener, listener_for, lite)
        else:
            await self._events_manager._register_key_listener(listener, listener_for, lite)

    # noinspection PyProtectedMember
    @_pre_call_cache
    async def remove_map_listener(self, listener: MapListener[K, V], listener_for: Optional[K | Filter] = None) -> None:
        if listener is None:
            raise ValueError(_SPECIFY_MAP_LISTENER)

        if listener_for is None or isinstance(listener_for, Filter):
            await self._events_manager._remove_filter_listener(listener, listener_for)
        else:
            await self._events_manager._remove_key_listener(listener, listener_for)

    async def _get_all_remote(self, keys: set[K]) -> AsyncIterator[MapEntry[K, V]]:
        dispatcher: StreamingDispatcher[MapEntry[K, V]] = self._request_factory.get_all_request(keys)
        await dispatcher.dispatch(self._stream_handler)
        return dispatcher

    @_pre_call_cache
    async def put_all(self, kv_map: dict[K, V], ttl: Optional[int] = 0) -> None:
        dispatcher = self._request_factory.put_all_request(kv_map, ttl)
        with _CacheMutation.for_frames(self, self._request_factory._write_keys(dispatcher)):
            await dispatcher.dispatch(self._stream_handler)

    @_pre_call_cache
    async def clear(self) -> None:
        dispatcher: Dispatcher = self._request_factory.clear_request()
        with _CacheMutation(self, None):
            await dispatcher.dispatch(self._stream_handler)

    async def destroy(self) -> None:
        if not self._stream_handler._closed:
            await self._events_manager._wait_ready()
            dispatcher: Dispatcher = self._request_factory.destroy_request()
            # A Destroyed event may precede the server's completion of our own destroy.
            self._stream_handler._destroying = True
            try:
                await dispatcher.dispatch(self._stream_handler)
            finally:
                self._stream_handler._destroying = False
                if self.destroyed:
                    await self._stream_handler.close()
            # Now do everything that is done for release
            self._internal_emitter.once(MapLifecycleEvent.RELEASED.value)
            self._internal_emitter.emit(MapLifecycleEvent.RELEASED.value, self.name)
            await self._stream_handler.close()

    async def release(self) -> None:
        if self.active:
            self._stop_readers()
            self._invalidate_pages()
            await self._stream_handler.close()
            self._internal_emitter.once(MapLifecycleEvent.RELEASED.value)
            self._internal_emitter.emit(MapLifecycleEvent.RELEASED.value, self.name)

    @_pre_call_cache
    async def truncate(self) -> None:
        dispatcher: Dispatcher = self._request_factory.truncate_request()
        with _CacheMutation(self, None):
            await dispatcher.dispatch(self._stream_handler)
            # The lifecycle event may arrive after this acknowledgement.
            self._invalidate_pages()

    @_pre_call_cache
    async def remove(self, key: K) -> Optional[V]:
        dispatcher: UnaryDispatcher[Optional[V]] = self._request_factory.remove_request(key)
        with _CacheMutation.for_frames(self, self._request_factory._write_keys(dispatcher)):
            await dispatcher.dispatch(self._stream_handler)
            return dispatcher.result()

    @_pre_call_cache
    async def remove_mapping(self, key: K, value: V) -> bool:
        dispatcher: UnaryDispatcher[bool] = self._request_factory.remove_mapping_request(key, value)
        with _CacheMutation.for_frames(self, self._request_factory._write_keys(dispatcher)) as write:
            await dispatcher.dispatch(self._stream_handler)
            changed = dispatcher.result()
            write.unchanged = not changed
            return changed

    @_pre_call_cache
    async def replace(self, key: K, value: V) -> Optional[V]:
        dispatcher: UnaryDispatcher[Optional[V]] = self._request_factory.replace_request(key, value)
        with _CacheMutation.for_frames(self, self._request_factory._write_keys(dispatcher)):
            await dispatcher.dispatch(self._stream_handler)
            return dispatcher.result()

    @_pre_call_cache
    async def replace_mapping(self, key: K, old_value: V, new_value: V) -> bool:
        dispatcher: UnaryDispatcher[bool] = self._request_factory.replace_mapping_request(key, old_value, new_value)
        with _CacheMutation.for_frames(self, self._request_factory._write_keys(dispatcher)) as write:
            await dispatcher.dispatch(self._stream_handler)
            changed = dispatcher.result()
            write.unchanged = not changed
            return changed

    async def _contains_remote(self, key: K) -> bool:
        dispatcher: UnaryDispatcher[bool] = self._request_factory.contains_key_request(key)
        await dispatcher.dispatch(self._stream_handler)
        return dispatcher.result()

    @_pre_call_cache
    async def contains_entry(self, key: K, value: V) -> bool:
        dispatcher = self._request_factory.contains_entry_request(key, value)
        await dispatcher.dispatch(self._stream_handler)
        return dispatcher.result()

    @_pre_call_cache
    async def contains_value(self, value: V) -> bool:
        dispatcher: UnaryDispatcher[bool] = self._request_factory.contains_value_request(value)
        await dispatcher.dispatch(self._stream_handler)
        return dispatcher.result()

    @_pre_call_cache
    async def is_empty(self) -> bool:
        dispatcher: UnaryDispatcher[bool] = self._request_factory.is_empty_request()
        await dispatcher.dispatch(self._stream_handler)
        return dispatcher.result()

    @_pre_call_cache
    async def is_ready(self) -> bool:
        dispatcher: UnaryDispatcher[bool] = self._request_factory.is_ready_request()
        await dispatcher.dispatch(self._stream_handler)
        return dispatcher.result()

    @_pre_call_cache
    async def size(self) -> int:
        dispatcher: UnaryDispatcher[int] = self._request_factory.size_request()
        await dispatcher.dispatch(self._stream_handler)
        return dispatcher.result()

    async def invoke(self, key: K, processor: EntryProcessor[R]) -> Optional[R]:
        dispatcher: UnaryDispatcher[Optional[R]] = self._request_factory.invoke_request(key, processor)
        frames = self._request_factory._invoke_keys(dispatcher)
        assert frames is not None
        identities = tuple(self._serializer._key_identity(frame) for frame in frames)
        await _wait_for_cache(self)
        self._request_factory._bind_invoke(dispatcher)
        with _CacheMutation(self, None, identities=identities):
            await dispatcher.dispatch(self._stream_handler)
            return dispatcher.result()

    async def invoke_all(
        self,
        processor: EntryProcessor[R],
        keys: Optional[set[K] | tuple[K, ...]] = None,
        filter: Optional[Filter] = None,
    ) -> AsyncIterator[MapEntry[K, R]]:
        dispatcher: StreamingDispatcher[MapEntry[K, R]] = self._request_factory.invoke_all_request(
            processor, keys, filter
        )
        frames = self._request_factory._invoke_keys(dispatcher)
        identities = None if frames is None else tuple(self._serializer._key_identity(frame) for frame in frames)
        await _wait_for_cache(self)
        if frames == ():
            # An empty selection must not trigger the whole-cache mutation fence.
            return _EmptyStream()
        # Returning the iterator does not complete the mutation. Finish even if the
        # caller never iterates, cancels, or receives a terminal error after rows.
        self._request_factory._bind_invoke(dispatcher)
        write = _CacheMutation(self, None, identities=identities)
        dispatcher._on_terminal = write.finish
        try:
            await dispatcher.dispatch(self._stream_handler)
        except BaseException:
            write.finish(True)
            raise
        return dispatcher

    async def aggregate(
        self, aggregator: EntryAggregator[R], keys: Optional[set[K]] = None, filter: Optional[Filter] = None
    ) -> Optional[R]:
        dispatcher: UnaryDispatcher[Optional[R]] = self._request_factory.aggregate_request(aggregator, keys, filter)
        await _wait_for_cache(self)
        await dispatcher.dispatch(self._stream_handler)
        return dispatcher.result()

    @_pre_call_cache
    async def values(
        self, filter: Optional[Filter] = None, comparator: Optional[Comparator] = None, by_page: bool = False
    ) -> QueryIterator[V]:
        if by_page and comparator is None and filter is None:
            page_dispatcher: PagingDispatcher[V] = self._request_factory.page_request(values_only=True)
            await page_dispatcher.dispatch(self._stream_handler)
            return page_dispatcher
        else:
            dispatcher: StreamingDispatcher[V] = self._request_factory.values_request(filter, comparator)
            await dispatcher.dispatch(self._stream_handler)
            return dispatcher

    # gTODO
    @_pre_call_cache
    async def _view_extract(self, processor: ExtractorProcessor[E], predicate: Filter) -> QueryIterator[MapEntry[K, E]]:
        dispatcher: StreamingDispatcher[MapEntry[K, E]] = self._request_factory.invoke_all_request(
            processor, filter=predicate, _view_query=True
        )
        await dispatcher.dispatch(self._stream_handler)
        return dispatcher

    @_pre_call_cache
    async def _view_entries(self, filter: Filter) -> QueryIterator[MapEntry[K, V]]:
        dispatcher: StreamingDispatcher[MapEntry[K, V]] = self._request_factory.entries_request(
            filter, retain_value=True
        )
        await dispatcher.dispatch(self._stream_handler)
        return dispatcher

    @_pre_call_cache
    async def _view_key_frames(self, predicate: Filter) -> QueryIterator[bytes]:
        dispatcher = self._request_factory.key_frames_request(predicate)
        await dispatcher.dispatch(self._stream_handler)
        return dispatcher

    @_pre_call_cache
    async def keys(self, filter: Optional[Filter] = None, by_page: bool = False) -> QueryIterator[K]:
        if by_page and filter is None:
            page_dispatcher: PagingDispatcher[K] = self._request_factory.page_request(keys_only=True)
            await page_dispatcher.dispatch(self._stream_handler)
            return page_dispatcher
        else:
            dispatcher: StreamingDispatcher[K] = self._request_factory.keys_request(filter)
            await dispatcher.dispatch(self._stream_handler)
            return dispatcher

    @_pre_call_cache
    async def entries(
        self, filter: Optional[Filter] = None, comparator: Optional[Comparator] = None, by_page: bool = False
    ) -> QueryIterator[MapEntry[K, V]]:
        if by_page and comparator is None and filter is None:
            page_dispatcher: PagingDispatcher[MapEntry[K, V]] = self._request_factory.page_request()
            await page_dispatcher.dispatch(self._stream_handler)
            return page_dispatcher
        else:
            dispatcher: StreamingDispatcher[MapEntry[K, V]] = self._request_factory.entries_request(filter, comparator)
            await dispatcher.dispatch(self._stream_handler)
            return dispatcher

    @_pre_call_cache
    async def add_index(
        self, extractor: ValueExtractor[T, E], ordered: bool = False, comparator: Optional[Comparator] = None
    ) -> None:
        if extractor is None:
            raise ValueError(_SPECIFY_EXTRACTOR)

        dispatcher: Dispatcher = self._request_factory.add_index_request(extractor, ordered, comparator)
        await dispatcher.dispatch(self._stream_handler)

    @_pre_call_cache
    async def remove_index(self, extractor: ValueExtractor[T, E]) -> None:
        if extractor is None:
            raise ValueError(_SPECIFY_EXTRACTOR)

        dispatcher: Dispatcher = self._request_factory.remove_index_request(extractor)
        await dispatcher.dispatch(self._stream_handler)


class TlsOptions:
    """
    Options specific to the configuration of TLS.
    """

    ENV_CA_CERT = "COHERENCE_TLS_CERTS_PATH"
    """
    Environment variable to configure the path to CA certificates
    """
    ENV_CLIENT_CERT = "COHERENCE_TLS_CLIENT_CERT"
    """
    Environment variable to configure the path to client certificates
    """
    ENV_CLIENT_KEY = "COHERENCE_TLS_CLIENT_KEY"
    """
    Environment variable to configure the path to client key
    """

    def __init__(
        self,
        locked: bool = False,
        enabled: bool = False,
        ca_cert_path: str | None = None,
        client_cert_path: str | None = None,
        client_key_path: str | None = None,
    ) -> None:
        """
        Construct a new :func:`coherence.client.TlsOptions`

        :param locked: If `true`, prevents further mutations to the options.
        :param enabled: Enable/disable TLS support.
        :param ca_cert_path: the path to the CA certificate. If not specified then its configured using the
            environment variable COHERENCE_TLS_CERTS_PATH
        :param client_cert_path: the path to the client certificate. If not specified then its configured using the
            environment variable COHERENCE_TLS_CLIENT_CERT
        :param client_key_path: the path to the client certificate key. If not specified then its configured using the
            environment variable COHERENCE_TLS_CLIENT_KEY
        """
        self._locked = locked
        self._enabled = enabled

        self._ca_cert_path = os.getenv(TlsOptions.ENV_CA_CERT, ca_cert_path)
        self._client_cert_path = os.getenv(TlsOptions.ENV_CLIENT_CERT, client_cert_path)
        self._client_key_path = os.getenv(TlsOptions.ENV_CLIENT_KEY, client_key_path)

    @property
    def enabled(self) -> bool:
        """
        Property to set/get the boolean state if TLS is enabled(true) or disabled(false)
        """
        return self._enabled

    @enabled.setter
    def enabled(self, enabled: bool) -> None:
        if self.is_locked():
            return
        else:
            self._enabled = enabled

    @property
    def ca_cert_path(self) -> Optional[str]:
        """
        Property to set/get the path to the CA certificate
        """
        return self._ca_cert_path

    @ca_cert_path.setter
    def ca_cert_path(self, ca_cert_path: str) -> None:
        if self.is_locked():
            return
        else:
            self._ca_cert_path = ca_cert_path

    @property
    def client_cert_path(self) -> Optional[str]:
        """
        Property to set/get the path to the client certificate.
        """
        return self._client_cert_path

    @client_cert_path.setter
    def client_cert_path(self, client_cert_path: str) -> None:
        if self.is_locked():
            return
        else:
            self._client_cert_path = client_cert_path

    @property
    def client_key_path(self) -> Optional[str]:
        """
        Property to set/get the path to the client certificate key.
        """
        return self._client_key_path

    @client_key_path.setter
    def client_key_path(self, client_key_path: str) -> None:
        if self.is_locked():
            return
        else:
            self._client_key_path = client_key_path

    def locked(self) -> None:
        """
        Once called, no further mutations can be made.
        """
        self._locked = True

    def is_locked(self) -> bool:
        return self._locked

    def __str__(self) -> str:
        return (
            f"TlsOptions(enabled={self.enabled}, ca-cert-path={self.ca_cert_path}, "
            f"client-cert-path={self.client_cert_path}, client-key-path={self.client_key_path})"
        )


class Options:
    """
    Supported :func:`coherence.client.Session` options.
    """

    ENV_SERVER_ADDRESS = "COHERENCE_SERVER_ADDRESS"
    """
    Environment variable to specify the Coherence gRPC server address for the client to connect to. The
    environment variable is used if address is not passed as an argument in the constructor. If the environment
    variable is not set and address is not passed as an argument then `DEFAULT_ADDRESS` is used. One can also
    use the 'coherence' resolver address of "coherence:///host:port" to connect to the Coherence Name
    Service, running on the cluster port, and automatically discover the gRPC proxy addresses and one of them
    will be randomly picked.
    """
    ENV_REQUEST_TIMEOUT = "COHERENCE_CLIENT_REQUEST_TIMEOUT"
    """
    Environment variable to specify the request timeout for each remote call. The environment variable is used if
    request timeout is not passed as an argument in the constructor. If the environment variable is not set and
    request timeout is not passed as an argument then `DEFAULT_REQUEST_TIMEOUT` of 30 seconds is used
    """
    ENV_READY_TIMEOUT = "COHERENCE_READY_TIMEOUT"
    """
    Environment variable to specify the maximum amount of time an NamedMap or NamedCache operations may wait for the
    underlying gRPC channel to be ready.  This is independent of the request timeout which sets a deadline on how
    long the call may take after being dispatched.
    """
    ENV_SESSION_DISCONNECT_TIMEOUT = "COHERENCE_SESSION_DISCONNECT_TIMEOUT"
    """
    Environment variable to specify the maximum amount of time, in seconds, a Session may remain in a disconnected
    state without successfully reconnecting.
    """

    DEFAULT_ADDRESS: Final[str] = "localhost:1408"
    """The default target address to connect to Coherence gRPC server."""
    DEFAULT_SCOPE: Final[str] = ""
    """The default scope."""
    DEFAULT_REQUEST_TIMEOUT: Final[float] = 30.0
    """The default request timeout."""
    DEFAULT_READY_TIMEOUT: Final[float] = 0
    """
    The default ready timeout is 0 which disables the feature by default.  Explicitly configure the ready timeout
    session option or use the environment variable to specify a positive value indicating how many seconds an RPC will
    wait for the underlying channel to be ready before failing.
    """
    DEFAULT_SESSION_DISCONNECT_TIMEOUT: Final[float] = 30.0
    """
    The default maximum time a session may be in a disconnected state without having successfully reconnected.
    """
    DEFAULT_FORMAT: Final[str] = "json"
    """The default serialization format"""

    def __init__(
        self,
        address: str = DEFAULT_ADDRESS,
        scope: str = DEFAULT_SCOPE,
        request_timeout_seconds: float = DEFAULT_REQUEST_TIMEOUT,
        ready_timeout_seconds: float = DEFAULT_READY_TIMEOUT,
        session_disconnect_seconds: float = DEFAULT_SESSION_DISCONNECT_TIMEOUT,
        ser_format: str = DEFAULT_FORMAT,
        channel_options: Optional[Sequence[Tuple[str, Any]]] = None,
        tls_options: Optional[TlsOptions] = None,
        pof_context: Optional[PofContext] = None,
        verified_v1_expiry: Sequence[VerifiedV1Expiry] | None = None,
        *,
        transport: Transport = Transport.GRPC,
        extend: ExtendOptions | None = None,
        guarded_cache_operations: bool = False,
    ) -> None:
        """
        Construct a new :func:`coherence.client.Options`

        :param address: Address of the target Coherence cluster gRPC endpoint of the form "host:port" to connect to.
          If not explicitly set, this defaults to :func:`coherence.client.Options.DEFAULT_ADDRESS`. See
          also :func:`coherence.client.Options.ENV_SERVER_ADDRESS`. One can also use the 'coherence' gRPC resolver
          address of "coherence:///host:port" to connect to the Coherence Name Service, running on the
          cluster port, and automatically discover the gRPC endpoints.
        :param scope: scope name used to link this :func:`coherence.client.Options` to the
          corresponding `ConfigurableCacheFactory` on the server.
        :param request_timeout_seconds: Defines the request timeout, in `seconds`, that will be applied to each
          remote call. If not explicitly set, this defaults to :func:`coherence.client.Options.DEFAULT_REQUEST_TIMEOUT`.
          See also :func:`coherence.client.Options.ENV_REQUEST_TIMEOUT`
        :param ready_timeout_seconds: Defines the ready timeout, in `seconds`.  If this is a positive
          float value, remote calls will not fail immediately if no connection is available.  If this is a value of zero
          or less, then remote calls will fail-fast.  If not explicitly configured, the default of 0 is assumed.

          See also :class:`coherence.client.Options.ENV_READY_TIMEOUT`
        :param session_disconnect_seconds: Defines the maximum time, in `seconds`, that a session may remain in
          a disconnected state without successfully reconnecting.
        :param ser_format: The serialization format. Defaults to `json`. Select `pof` for native typed POF values.
        :param channel_options: The `gRPC` `ChannelOptions`. See
            https://grpc.github.io/grpc/python/glossary.html#term-channel_arguments and
            https://github.com/grpc/grpc/blob/master/include/grpc/impl/grpc_types.h
        :param tls_options: Optional TLS configuration.
        :param pof_context: Classic portable class registrations for ``ser_format="pof"``. The session
            takes a snapshot when created.
        :param verified_v1_expiry: Explicitly qualified live proxy UUIDs and operations.
            Omit to reject nonzero v1 bulk and conditional expiry.
        :param transport: Session provider. Defaults to gRPC.
        :param extend: Required only with Transport.EXTEND and explicit POF serialization.
        :param guarded_cache_operations: Require fresh CacheService 4 owner evidence for
            ordered pages, nonzero bulk/conditional expiry and maintained aggregation.
            gRPC only. Independent deployment checks still apply; no unguarded fallback.
        """
        if not isinstance(transport, Transport):
            raise TypeError("Expected a Transport")
        self._transport = transport
        self._extend = extend
        if type(guarded_cache_operations) is not bool:
            raise TypeError("guarded_cache_operations must be a boolean")
        self._guarded_cache_operations = guarded_cache_operations
        self._request_timeout_seconds = Options._get_float_from_env(
            Options.ENV_REQUEST_TIMEOUT, request_timeout_seconds
        )
        if transport is Transport.EXTEND:
            if (
                address != self.DEFAULT_ADDRESS
                or channel_options is not None
                or tls_options is not None
                or verified_v1_expiry is not None
                or guarded_cache_operations
                or ready_timeout_seconds != self.DEFAULT_READY_TIMEOUT
                or session_disconnect_seconds != self.DEFAULT_SESSION_DISCONNECT_TIMEOUT
            ):
                raise ValueError("Cannot combine gRPC options with Extend")
            self._address = self._extend_address(extend, ser_format, pof_context, scope)
            self._ready_timeout_seconds = 0.0
            self._session_disconnect_timeout_seconds = 0.0
        else:
            if extend is not None:
                raise ValueError("ExtendOptions requires Transport.EXTEND")
            self._address = os.getenv(Options.ENV_SERVER_ADDRESS, address)
            self._ready_timeout_seconds = Options._get_float_from_env(Options.ENV_READY_TIMEOUT, ready_timeout_seconds)
            self._session_disconnect_timeout_seconds = Options._get_float_from_env(
                Options.ENV_SESSION_DISCONNECT_TIMEOUT, session_disconnect_seconds
            )

        self._scope = scope
        self._ser_format = ser_format
        self._pof_context = pof_context
        self._verified_v1_expiry = _expiry_snapshot(verified_v1_expiry)

        if channel_options is not None:
            self._channel_options = channel_options

        if tls_options is not None:
            self._tls_options = tls_options

    def _extend_address(
        self, extend: ExtendOptions | None, ser_format: str, pof_context: PofContext | None, scope: str
    ) -> str:
        if not isinstance(extend, ExtendOptions) or ser_format != "pof":
            raise ValueError("Extend requires ExtendOptions and ser_format='pof'")
        if pof_context is not None and not isinstance(pof_context, PofContext):
            raise ValueError("Extend requires a PofContext for portable registrations")
        if scope != self.DEFAULT_SCOPE and not extend.proxy_service:
            raise OperationNotSupportedError("An Extend scope requires an explicit proxy service")
        extend._service(scope)
        if (
            type(self._request_timeout_seconds) not in (float, int)
            or not math.isfinite(self._request_timeout_seconds)
            or self._request_timeout_seconds <= 0
        ):
            raise ValueError("Expected a finite positive Extend request timeout")
        host = f"[{extend.host}]" if ":" in extend.host else extend.host
        return f"{host}:{extend.port}"

    @property
    def transport(self) -> Transport:
        return self._transport

    @property
    def extend(self) -> ExtendOptions | None:
        return self._extend

    async def _resolve_ns_address(self) -> None:
        if self.address.startswith("coherence:///"):
            # Remove the prefix and split into host and port
            _, ns_addr = self._address.split("coherence:///", 1)

            # Resolve to grpc address from nameservice address
            self._address = await AsyncNSLookup._resolve_nslookup_address(ns_addr)

    @property
    def tls_options(self) -> Optional[TlsOptions]:
        """
        Returns the TLS-specific configuration options.

        :return: the TLS-specific configuration options.
        """
        return getattr(self, "_tls_options", None)

    @tls_options.setter
    def tls_options(self, tls_options: TlsOptions) -> None:
        """
        Sets the TLS-specific configuration options.

        :param tls_options: the TLS-specific configuration options.
        """
        if self.transport is Transport.EXTEND:
            raise ValueError("Cannot set gRPC TLS options on Extend")
        self._tls_options = tls_options

    @property
    def address(self) -> str:
        """
        Return the IPv4 host address and port in the format of ``[host]:[port]``.

        :return: the IPv4 host address and port in the format of ``[host]:[port]``.
        """
        return self._address

    @property
    def scope(self) -> str:
        """
        Return the scope name used to link this `Session` with to the corresponding `ConfigurableCacheFactory` on the
        server.

        :return: the scope name used to link this `Session` with to the corresponding `ConfigurableCacheFactory` on the
         server.
        """
        return self._scope

    @property
    def format(self) -> str:
        """
        The session serialization format, either ``json`` (default) or ``pof``.

        :return: the serialization format used by this session.
        """
        return self._ser_format

    @property
    def verified_v1_expiry(self) -> tuple[VerifiedV1Expiry, ...]:
        """Operator-provided qualifications, frozen when options were constructed."""
        return self._verified_v1_expiry

    @property
    def guarded_cache_operations(self) -> bool:
        """Whether deployment-sensitive gRPC calls require fresh owner guards."""
        return self._guarded_cache_operations

    @property
    def pof_context(self) -> Optional[PofContext]:
        """Portable class registrations for new POF sessions."""
        return self._pof_context

    @property
    def request_timeout_seconds(self) -> float:
        """
        Returns the request timeout in `seconds`

        :return: the request timeout in `seconds`
        """
        return self._request_timeout_seconds

    @property
    def ready_timeout_seconds(self) -> float:
        """
        Returns the ready timeout in `seconds`.

        :return: the ready timeout in `seconds`
        """
        return self._ready_timeout_seconds

    @property
    def session_disconnect_timeout_seconds(self) -> float:
        """
        Returns the ready timeout in `seconds`.

        :return: the ready timeout in `seconds`
        """
        return self._session_disconnect_timeout_seconds

    @property
    def channel_options(self) -> Optional[Sequence[Tuple[str, Any]]]:
        """
        Return the `gRPC` `ChannelOptions`.

        :return: the `gRPC` `ChannelOptions`.
        """
        return getattr(self, "_channel_options", None)

    @channel_options.setter
    def channel_options(self, channel_options: Sequence[Tuple[str, Any]]) -> None:
        """
        Set the `gRPC` `ChannelOptions`.

        :param channel_options: the `gRPC` `ChannelOptions`.
        """
        if self.transport is Transport.EXTEND:
            raise ValueError("Cannot set gRPC channel options on Extend")
        self._channel_options = channel_options

    @staticmethod
    def _get_float_from_env(variable_name: str, default_value: float) -> float:
        """
        Return a float value parsed from the provided environment variable name.

        :param variable_name: the environment variable name
        :param default_value: the value to use if the environment variable is not set

        :return: the float value from the environment or the default if the value can't be parsed
          or the environment variable is not set
        """
        timeout = os.getenv(variable_name)
        if timeout is not None:
            time_out: float = default_value
            try:
                time_out = float(timeout)
            except ValueError:
                COH_LOG.warning(
                    "The timeout value of [%s] specified by environment variable [%s] cannot be converted to a float",
                    timeout,
                    variable_name,
                )

            return time_out
        else:
            return default_value

    def __str__(self) -> str:
        return (
            f"Options(address={self.address}, scope={self.scope}, format={self.format},"
            f" request-timeout-seconds={self.request_timeout_seconds}, "
            f"ready-timeout-seconds={self.ready_timeout_seconds}, "
            f"session-disconnect-timeout-seconds={self.session_disconnect_timeout_seconds}, "
            f"tls-options={self.tls_options}, "
            f"channel-options={self.channel_options})"
        )


def _get_channel_creds(tls_options: TlsOptions) -> grpc.ChannelCredentials:
    client_cert: bytes | None = None
    client_key: bytes | None = None
    ca_cert: bytes | None = None

    if tls_options.client_cert_path is not None:
        with open(tls_options.client_cert_path, "rb") as f:
            client_cert = f.read()
    if tls_options.client_key_path is not None:
        with open(tls_options.client_key_path, "rb") as f:
            client_key = f.read()
    if tls_options.ca_cert_path is not None:
        with open(tls_options.ca_cert_path, "rb") as f:
            ca_cert = f.read()

    credentials = grpc.ssl_channel_credentials(ca_cert, client_key, client_cert)

    return credentials


class Session:
    """
    Session represents a logical connection to an endpoint. It also acts as a factory for creating caches.

    This class emits the following events:

        1. :class:`coherence.event.MapLifecycleEvent.DESTROYED`: when the underlying cache is destroyed
        2. :class:`coherence.event.MapLifecycleEvent.TRUNCATED`: When the underlying cache is truncated
        3. :class:`coherence.event.MapLifecycleEvent.RELEASED`: When the underlying cache is released
        4. :class:`coherence.event.SessionLifecycleEvent.CONNECT`: when the Session detects the underlying `gRPC`
            channel has connected.
        5. :class:`coherence.event.SessionLifecycleEvent.DISCONNECT`: when the Session detects the underlying `gRPC`
            channel has disconnected
        6. :class:`coherence.event.SessionLifecycleEvent.RECONNECTED`: when the Session detects the underlying `gRPC`
            channel has re-connected
        7. :class:`coherence.event.SessionLifecycleEvent.CLOSED`: when the Session has been closed

    """

    def _init_session(self, options: Options, serializer: Serializer) -> None:
        self._closed: bool = False
        self._session_id: str = str(uuid.uuid4())
        self._ready: bool = False
        self._initialized: bool = False
        self._ready_event = asyncio.Event()
        self._caches: dict[str, NamedCache[Any, Any]] = dict()
        self._lock: asyncio.Lock = asyncio.Lock()
        self._session_options = options
        # Older gRPC option objects predate explicit provider selection.
        self._transport: Transport = getattr(options, "transport", Transport.GRPC)
        self._serializer = serializer
        self._emitter: EventEmitter = EventEmitter()
        self._close_lock = asyncio.Lock()
        self._scope = self._session_options.scope
        self._ready_timeout_seconds: float = self._session_options.ready_timeout_seconds
        self._ready_enabled: bool = self._ready_timeout_seconds > 0

    def __init__(self, session_options: Optional[Options] = None):
        """
        Construct a new `Session` based on the provided :func:`coherence.client.Options`

        :param session_options: the provided :func:`coherence.client.Options`
        """
        selected = session_options if session_options is not None else Options()
        if getattr(selected, "transport", Transport.GRPC) is not Transport.GRPC:
            raise ValueError("Use await Session.create(options) to negotiate Extend")
        self._init_session(selected, SerializerRegistry.serializer(selected.format, selected.pof_context))

        interceptors = [
            _InterceptorUnaryUnary(self),
            _InterceptorUnaryStream(self),
            _InterceptorStreamUnary(self),
        ]

        # Bidirectional streams use explicit read/write ownership. Pass their
        # readiness option directly; an interceptor introduces an async request
        # iterator that can outlive a remotely closed stream.

        options: Sequence[tuple[str, Any]] = [
            ("grpc.min_reconnect_backoff_ms", 1100),
            ("grpc.max_reconnect_backoff_ms", 3000),
            ("grpc.lb_policy_name", "round_robin"),
        ]

        self._is_server_grpc_v1 = False
        self._v1_init_response_details: dict[str, Any] = dict()

        if self._session_options.tls_options is None:
            self._channel: grpc.aio.Channel = grpc.aio.insecure_channel(
                self._session_options.address,
                options=(
                    options if self._session_options.channel_options is None else self._session_options.channel_options
                ),
                interceptors=interceptors,
            )
        else:
            creds: grpc.ChannelCredentials = _get_channel_creds(self._session_options.tls_options)
            self._channel = grpc.aio.secure_channel(
                self._session_options.address,
                creds,
                options=(
                    options if self._session_options.channel_options is None else self._session_options.channel_options
                ),
                interceptors=interceptors,
            )

        self._handshake = _Handshake(self)
        self._messaging = Messaging(self)
        self._queues = _Queues(self)
        self._topics = _Topics(self)

        self._state_change: Task[None] | None = None
        self._watch_task = asyncio.create_task(watch_channel_state(self))
        self._channel.get_state(True)  # trigger connect

    @staticmethod
    async def create(session_options: Optional[Options] = None) -> Session:
        if session_options is None:
            session_options = Options()
        if getattr(session_options, "transport", Transport.GRPC) is Transport.EXTEND:
            if not isinstance(session_options, Options):
                raise TypeError("Extend requires explicit Options")
            from ._extend_client import ExtendSession

            return await ExtendSession.open(session_options)
        await session_options._resolve_ns_address()
        session: Session = Session(session_options)
        await session._set_ready(False)
        try:
            await session._handshake.handshake()
        except BaseException:
            await session.close()
            raise
        if session._protocol_version > 0:
            COH_LOG.info(
                f"Session(id={session.session_id}, connected to [{session._session_options.address}]"
                f" proxy-version={session._proxy_version}, protocol-version={session._protocol_version}"
                f" proxy-member-id={session._proxy_member_id})"
            )
        else:
            COH_LOG.info(
                f"Session(id={session.session_id}, connected to [{session._session_options.address}]"
                f" protocol-version={session._protocol_version})"
            )
        return session

    # noinspection PyTypeHints
    @_pre_call_session
    def on(
        self,
        event: Literal[MapLifecycleEvent.DESTROYED] | Literal[MapLifecycleEvent.RELEASED] | SessionLifecycleEvent,
        callback: Callable[[str], None] | Callable[[], None],
    ) -> None:
        """
        Register a callback to be invoked when the following events are raised:

        * MapLifecycleEvent.DESTROYED
        * MapLifecycleEvent.RELEASED
        * Any SessionLifecycleEvent

        The callbacks defined for MapLifecycleEvent DESTROYED and RELEASED should accept a single string
        argument representing the cache name that the event was raised for.

        The SessionLifecycleEvent callbacks should not accept call arguments.
        :param event:     the event to listener for
        :param callback:  the callback to invoke when the event is raised
        """
        if event == SessionLifecycleEvent.CONNECTED and self.is_ready():
            callback()  # type: ignore
            return

        self._emitter.on(str(event.value), callback)

    @property
    def transport(self) -> Transport:
        """The provider chosen at session creation. It never changes on failure."""
        return self._transport

    @property
    def capabilities(self) -> SessionCapabilities:
        """Adapter support and negotiated versions. Inspect readiness separately."""
        return _grpc_capabilities(self._protocol_version, self.format == "pof", self.closed)

    @property
    def channel(self) -> grpc.aio.Channel:
        """
        Return the underlying `gRPC` Channel used by this session.

        :return: the underlying `gRPC` Channel used by this session.
        """
        return self._channel

    @property
    def scope(self) -> str:
        """
        Return the scope name used to link this `Session` with to the corresponding `ConfigurableCacheFactory` on the
        server.

        :return: the scope name used to link this `Session` with to the corresponding `ConfigurableCacheFactory` on the
          server.
        """
        return self._scope

    @property
    def format(self) -> str:
        """
        Returns the default serialization format used by the `Session`

        :return: the default serialization format used by the `Session`
        """
        return self._serializer.format

    @property
    def options(self) -> Options:
        """
        Return the :func:`coherence.client.Options` (read-only) used to configure this session.

        :return: the :func:`coherence.client.Options` (read-only) used to configure this session.
        """
        return self._session_options

    @property
    def closed(self) -> bool:
        """
        Returns `True` if Session is closed else `False`.

        :return: `True` if Session is closed else `False`
        """
        return self._closed

    @property
    def session_id(self) -> str:
        """
        Returns this Session's ID.

        :return: this Session's ID
        """
        return self._session_id

    def __str__(self) -> str:
        if self._protocol_version > 0:
            return (
                f"Session(id={self.session_id}, closed={self.closed}, state={self._channel.get_state(False)},"
                f" caches/maps={len(self._caches)}, protocol-version={self._protocol_version} options={self.options}"
                f" proxy-version={self._proxy_version}, proxy-member-id={self._proxy_member_id})"
            )
        else:
            return (
                f"Session(id={self.session_id}, closed={self.closed}, state={self._channel.get_state(False)},"
                f" caches/maps={len(self._caches)}, protocol-version={self._protocol_version} options={self.options})"
            )

    async def get_queue(self, name: str) -> NamedQueue[V]:
        """Return a shared FIFO queue over gRPC v1 or a verified Extend cache."""
        return await self._queues.get(name, queue_pb.Queue)

    async def get_paged_queue(self, name: str) -> NamedQueue[V]:
        """Return a shared paged queue on a v1 session."""
        return await self._queues.get(name, queue_pb.PagedQueue)

    async def get_topic(self, name: str) -> NamedTopic[V]:
        """Open a named topic over gRPC v1 or a separately negotiated Extend Topics connection."""
        return await self._topics.get(name)

    async def get_deque(self, name: str) -> NamedDeque[V]:
        """Return a shared deque over gRPC v1 or a verified Extend cache."""
        return cast(NamedDeque[V], await self._queues.get(name, queue_pb.Deque))

    # noinspection PyProtectedMember
    @_pre_call_session
    async def get_cache(self, name: str, cache_options: Optional[CacheOptions] = None) -> NamedCache[K, V]:
        """
        Returns a :func:`coherence.client.NamedCache` for the specified cache name.

        :param name: the cache name
        :param cache_options: a :class:`coherence.client.CacheOptions`

        :return: Returns a :func:`coherence.client.NamedCache` for the specified cache name.
        """
        serializer = self._serializer
        near_options = cache_options.near_cache_options if cache_options is not None else None
        if near_options is not None:
            if near_options.encoded and self.format != "pof":
                raise OperationNotSupportedError("Encoded near caching requires a POF session")
            if near_options.mode == "refresh" and self.format != "pof":
                raise OperationNotSupportedError("Full frame refresh requires a POF session")
            if near_options.mode != "update":
                if self._protocol_version not in (0, 1) or self.format not in ("json", "pof"):
                    raise OperationNotSupportedError("Invalidating near caches require v0 or v1 with JSON or POF")
            elif self.format == "pof":
                raise OperationNotSupportedError(
                    "POF near caches require mode='refresh', 'invalidate', 'present' or 'auto'"
                )

        async with self._lock:
            if self._closed:
                raise RuntimeError("Session has been closed.")
            c = self._caches.get(name)
            if c is None:
                if self._protocol_version == 0:
                    c = NamedCacheClient(name, self, serializer, cache_options)
                    # initialize the event stream now to ensure lifecycle listeners will work as expected
                    try:
                        await c._events_manager._ensure_stream()
                        await c._post_create()
                    except BaseException:
                        await c.release()
                        raise
                else:
                    c = NamedCacheClientV1(name, self, serializer, cache_options)
                    try:
                        await c._ensure_cache()
                        await c._post_create()
                    except BaseException:
                        await c.release()
                        raise

                # Closing the session can race the initial ensure or subscription ACK.
                if self._closed:
                    await c.release()
                    raise RuntimeError("Session has been closed.")
                self._setup_event_handlers(c)
                self._caches.update({name: c})
            else:
                if c.options != cache_options:
                    raise ValueError(
                        "A NamedMap or NamedCache with the same name already exists with different CacheOptions"
                    )
            return c

    # noinspection PyProtectedMember
    @_pre_call_session
    async def get_map(self, name: str, cache_options: Optional[CacheOptions] = None) -> NamedMap[K, V]:
        """
        Returns a :func:`coherence.client.NameMap` for the specified cache name.

        :param name: the map name
        :param cache_options: a :class:`coherence.client.CacheOptions`

        :return: Returns a :func:`coherence.client.NamedMap` for the specified cache name.
        """
        return cast(NamedMap[K, V], await self.get_cache(name, cache_options))

    def is_ready(self) -> bool:
        """
        Returns
        :return:
        """
        if self._closed:
            return False

        return True if not self._ready_enabled else self._ready

    @property
    def _proxy_version(self) -> str:
        return self._handshake.proxy_version

    @property
    def _protocol_version(self) -> int:
        return self._handshake.protocol_version

    @property
    def _proxy_member_id(self) -> int:
        return self._handshake.proxy_member_id

    async def _set_ready(self, ready: bool) -> None:
        self._ready = ready and not self._closed
        if self._ready or self._closed:
            self._ready_event.set()
        else:
            self._ready_event.clear()

    async def _wait_for_ready(self) -> None:
        if self._closed:
            raise RuntimeError("Session has been closed.")
        if self._ready_enabled and not self._ready:
            timeout: float = self._ready_timeout_seconds
            COH_LOG.debug(f"Waiting for session {self.session_id} to become active; timeout=[{timeout} seconds]")
            try:
                async with asyncio.timeout(timeout):
                    while not self._ready:
                        await self._ready_event.wait()
                        if self._closed:
                            raise RuntimeError("Session has been closed.")
            except TimeoutError:
                s = "Deadline [{0} seconds] exceeded " "waiting for session {1} to become active".format(
                    str(timeout), self.session_id
                )
                raise TimeoutError(s)

    async def close(self) -> None:
        """Close the session and drain its gRPC connectivity watch."""
        # Keep cache release in the calling task (possibly a listener) and
        # make concurrent callers wait for shutdown to finish.
        async with self._close_lock:
            try:
                if not self._closed:
                    self._closed = True
                    await self._set_ready(False)
                    self._messaging.close()
                    for client in self._caches.values():
                        if isinstance(client, _NearCacheClient):
                            client._stop_readers()
                    self._emitter.emit(SessionLifecycleEvent.CLOSED.value)
                    if self._watch_task is not asyncio.current_task():
                        self._watch_task.cancel()
                        await asyncio.gather(self._watch_task, return_exceptions=True)

                    for cache in self._caches.copy().values():
                        await cache.release()
                    self._caches.clear()
            finally:
                if self._channel is not None:
                    await self._messaging.drain()
                    await self._channel.close()
                    self._channel = None
                # Drain the native completion on its owning loop. A cancelled
                # caller must leave it available to the next close attempt.
                if self._state_change is not None:
                    await asyncio.shield(self._state_change)
                    self._state_change = None

    def _setup_event_handlers(self, client: NamedCacheClient[K, V] | NamedCacheClientV1[K, V]) -> None:
        this: Session = self

        def on_destroyed(name: str) -> None:
            if this._caches.get(name) is client:
                del this._caches[name]
            self._emitter.emit(MapLifecycleEvent.DESTROYED.value, name)

        def on_released(name: str) -> None:
            if this._caches.get(name) is client:
                del this._caches[name]
            self._emitter.emit(MapLifecycleEvent.RELEASED.value, name)

        client.on(MapLifecycleEvent.DESTROYED, on_destroyed)
        client.on(MapLifecycleEvent.RELEASED, on_released)


# noinspection PyArgumentList
class _BaseInterceptor:
    """Base client interceptor to enable waiting for channel connectivity and
    set call timeouts.
    Having this base class and four concrete implementations is due to
    https://github.com/grpc/grpc/issues/31442"""

    def __init__(self, session: Session):
        self._session: Session = session

    @no_type_check  # disabling as typing info in gRPC is in protected packages
    async def _do_intercept(self, continuation, client_call_details, request):
        """
        Intercepts a gRPC call setting our specific options for the call.
        :param continuation:         the gRPC call continuation
        :param client_call_details:  the call details
        :param request:              the gRPC request (if any)
        :return:                     the result of the call
        """
        from . import _TIMEOUT_CONTEXT_VAR

        new_details = grpc.aio.ClientCallDetails(
            client_call_details.method,
            _TIMEOUT_CONTEXT_VAR.get(self._session.options.request_timeout_seconds),
            client_call_details.metadata,
            client_call_details.credentials,
            True if self._session._ready_enabled else None,
        )
        return await continuation(new_details, request)


class _InterceptorUnaryUnary(_BaseInterceptor, grpc.aio.UnaryUnaryClientInterceptor):
    """Interceptor for Unary/Unary calls."""

    @no_type_check  # disabling as typing info in gRPC is in protected packages
    async def intercept_unary_unary(self, continuation, client_call_details, request):
        return await self._do_intercept(continuation, client_call_details, request)


class _InterceptorUnaryStream(_BaseInterceptor, grpc.aio.UnaryStreamClientInterceptor):
    """Interceptor for Unary/Stream calls."""

    @no_type_check  # disabling as typing info in gRPC is in protected packages
    async def intercept_unary_stream(self, continuation, client_call_details, request):
        return await self._do_intercept(continuation, client_call_details, request)


class _InterceptorStreamUnary(_BaseInterceptor, grpc.aio.StreamUnaryClientInterceptor):
    """Interceptor for Stream/Unary calls."""

    @no_type_check  # disabling as typing info in gRPC is in protected packages
    async def intercept_stream_unary(self, continuation, client_call_details, request):
        return await self._do_intercept(continuation, client_call_details, request)


async def _wait_for_state_change(session: Session, state: grpc.ChannelConnectivity) -> None:
    channel = session.channel
    if not isinstance(channel, grpc.aio._channel.Channel):
        await channel.wait_for_state_change(state)
        return

    # grpcio's public wait_for_state_change uses an infinite native deadline.
    # Even a completed RPC held by the caller can postpone native SHUTDOWN
    # until the call is collected. Renew the same watch with a finite deadline
    # so close can drain it without cancelling or waiting for garbage collection.
    while not session.closed:
        if await channel._channel.watch_connectivity_state(state.value[0], time.time() + 0.25):
            return


# noinspection PyProtectedMember
async def watch_channel_state(session: Session) -> None:
    emitter: EventEmitter = session._emitter
    channel: grpc.aio.Channel = session.channel
    loop = asyncio.get_running_loop()
    timeout = session.options.session_disconnect_timeout_seconds
    deadline: float | None = None
    connected = False
    first_connect = True

    try:
        while True:
            state = channel.get_state(True)
            if state == grpc.ChannelConnectivity.SHUTDOWN:
                COH_LOG.info(f"Session [{session.session_id}] terminated.")
                if connected:
                    await session._set_ready(False)
                await session.close()
                return

            if state == grpc.ChannelConnectivity.READY:
                if not connected:
                    connected = True
                    deadline = None
                    event = SessionLifecycleEvent.CONNECTED if first_connect else SessionLifecycleEvent.RECONNECTED
                    first_connect = False
                    COH_LOG.info(f"Session [{session.session_id}] {event.name.lower()} to [{session.options.address}].")
                    await session._set_ready(True)
                    await emitter.emit_async(event.value)
            elif connected:
                # One deadline per outage, even if gRPC alternates between non-ready states.
                connected = False
                deadline = loop.time() + timeout
                COH_LOG.warning(
                    f"Session [{session.session_id}] disconnected from [{session.options.address}];"
                    f" will attempt reconnect."
                )
                await session._set_ready(False)
                await emitter.emit_async(SessionLifecycleEvent.DISCONNECTED.value)

            # Wait on the state we processed. A new state may already have arrived
            # while lifecycle callbacks were running.
            COH_LOG.debug("Waiting for state change from [%s]", state)
            try:
                # A pending state change can complete without yielding to the timer.
                if deadline is not None and loop.time() >= deadline:
                    raise TimeoutError
                async with asyncio.timeout_at(deadline):
                    # Cancelling the Python waiter leaves a native watch outstanding.
                    # Keep it alive across watcher cancellation and disconnect timeout.
                    session._state_change = asyncio.create_task(_wait_for_state_change(session, state))
                    await asyncio.shield(session._state_change)
                    session._state_change = None
            except TimeoutError:
                COH_LOG.error(f"Session [{session.session_id}] unable to reconnect within {timeout} seconds. Closing.")
                await session.close()
                return
    except asyncio.CancelledError:
        return


class _V0Iterator(QueryIterator[T]):
    """A v0 call belongs to just this iterator. Retire it before cancelling the RPC."""

    _stream: Any = None
    _closed = False

    @abc.abstractmethod
    async def _read(self) -> T: ...

    async def __anext__(self) -> T:
        if self._closed:
            raise StopAsyncIteration
        try:
            value = await self._read()
        except StopAsyncIteration:
            self._closed = True
            self._stream = None
            raise
        except BaseException as error:
            if self._closed:
                # grpc.aio can wake a pending read with CancelledError when
                # another task closes the call. Preserve caller cancellation.
                task = asyncio.current_task()
                if isinstance(error, Exception) or (
                    isinstance(error, asyncio.CancelledError) and task and not task.cancelling()
                ):
                    raise StopAsyncIteration from None
            await self.aclose()
            raise
        if self._closed:
            raise StopAsyncIteration
        return value

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        stream, self._stream = self._stream, None
        if stream is not None and hasattr(stream, "cancel") and not stream.done():
            stream.cancel()


class _EmptyStream(QueryIterator[T]):
    """An explicit empty processor selection owns no RPC or mutation fence."""

    async def __anext__(self) -> T:
        raise StopAsyncIteration

    async def aclose(self) -> None:
        pass


class _Stream(_V0Iterator[T]):
    def __init__(
        self,
        serializer: Serializer,
        stream: grpc.Channel.unary_stream,
        next_producer: Callable[[Serializer, grpc.Channel.unary_stream], Awaitable[T]],
    ) -> None:
        self._next_producer = next_producer
        self._serializer = serializer
        self._stream = stream

    async def _read(self) -> T:
        return await self._next_producer(self._serializer, self._stream)


class _PagedStream(_V0Iterator[T]):
    """Read the cookie first on each v0 page, including pages with no rows."""

    def __init__(
        self, client: NamedCacheClient[K, V], result_handler: Callable[[Serializer, Any], T], keys: bool = False
    ) -> None:
        self._client = client
        self._result_handler = result_handler
        self._serializer = client._request_factory.serializer
        self._cookie: bytes | None = b""
        self._keys = keys

    async def _read(self) -> T:
        while not self._closed:
            if self._stream is None:
                assert self._cookie is not None
                request: PageRequest = self._client._request_factory.page_request(self._cookie)
                stub = self._client._client_stub
                self._stream = stub.nextKeySetPage(request) if self._keys else stub.nextEntrySetPage(request)
                self._cookie = None

            async for item in self._stream:
                if self._closed:
                    raise StopAsyncIteration
                if self._cookie is None:
                    self._cookie = item.value if self._keys else item.cookie
                else:
                    return self._result_handler(self._serializer, item)

            self._stream = None
            if self._closed:
                break
            if self._cookie is None:
                raise ValueError("Missing paging cookie")
            if not self._cookie:
                break
        raise StopAsyncIteration


def _partition_rows(
    serializer: Serializer,
    stream: grpc.Channel.unary_stream,
    decode: Callable[[Serializer, Any], T],
    *,
    keys_only: bool = False,
) -> _Stream[T]:
    """Some v0 proxies repeat matching rows for partition-restricted queries."""
    seen: set[bytes] = set()

    async def next_unique(codec: Serializer, rows: grpc.Channel.unary_stream) -> T:
        async for row in rows:
            frame = row.value if keys_only else row.key
            if not frame:
                raise ValueError("Missing key in partition query")
            if frame not in seen:
                seen.add(frame)
                return decode(codec, row)
        raise StopAsyncIteration

    return _Stream(serializer, stream, next_unique)


def _key_deserializer(serializer: Serializer, item: Any) -> Any:
    return serializer.deserialize_key(item.value)


async def _key_frame_producer(serializer: Serializer, stream: grpc.Channel.unary_stream) -> bytes:
    async for item in stream:
        return item.value
    raise StopAsyncIteration


async def _key_producer(serializer: Serializer, stream: grpc.Channel.unary_stream) -> T:
    async for item in stream:
        return _key_deserializer(serializer, item)
    raise StopAsyncIteration


def _scalar_deserializer(serializer: Serializer, item: Any) -> Any:
    """
    Helper method to deserialize a key or value returned in a stream.

    :param serializer: the serializer that should be used
    :param item: the key or value to deserialize
    :return: the deserialized key or value
    """
    return serializer.deserialize(item.value)


def _entry_deserializer(serializer: Serializer, item: Any) -> MapEntry[Any, Any]:
    """
    Helper method to deserialize entries returned in a stream.

    :param serializer: the serializer that should be used to deserialize the entry
    :param item: the entry
    :return: the deserialized entry
    """
    return MapEntry._from_wire(serializer, item.key, item.value)


async def _scalar_producer(serializer: Serializer, stream: grpc.Channel.unary_stream) -> T:
    """
    Helper method to iterate over a stream and produce scalar results.

    :param serializer: the serializer that should be used to deserialize the scalar value
    :param stream: the gRPC stream
    :return: one or more deserialized scalar values
    """
    async for item in stream:
        return _scalar_deserializer(serializer, item)
    raise StopAsyncIteration


def _query_producer(codec: Serializer, frames: tuple[bytes, ...], mode: str, *, retain: bool = False) -> Any:
    keys = _BulkKeys(codec, frames)

    async def produce(serializer: Serializer, stream: Any) -> Any:
        async for item in stream:
            if mode == "frames":
                keys.check(item.value)
                return item.value
            if mode == "keys":
                return keys.decode(item.value)
            entry: MapEntry[Any, Any] = MapEntry._from_wire(
                serializer, item.key, item.value, retain_value=retain, keys=keys
            )
            return entry.value if mode == "values" else entry
        raise StopAsyncIteration

    return produce


def _bulk_producer(
    keys: _BulkKeys, *, processor: Callable[[bytes], Any] | None = None
) -> Callable[[Serializer, Any], Awaitable[MapEntry[Any, Any]]]:
    async def produce(serializer: Serializer, stream: Any) -> MapEntry[Any, Any]:
        async for item in stream:
            if processor is not None:
                return MapEntry._from_result(serializer, item.key, item.value, keys=keys, decode=processor)
            return MapEntry._from_wire(serializer, item.key, item.value, keys=keys)
        raise StopAsyncIteration

    return produce


async def _processor_result(serializer: Serializer, stream: grpc.Channel.unary_stream) -> MapEntry[K, V]:
    async for item in stream:
        return MapEntry._from_result(serializer, item.key, item.value)
    raise StopAsyncIteration


async def _view_entry_producer(serializer: Serializer, stream: grpc.Channel.unary_stream) -> MapEntry[K, V]:
    async for item in stream:
        return MapEntry._from_wire(serializer, item.key, item.value, retain_value=True)
    raise StopAsyncIteration


async def _entry_producer(serializer: Serializer, stream: grpc.Channel.unary_stream) -> MapEntry[K, V]:
    """
    Helper method to iterate over a stream and produce MapEntry instances
    .
    :param serializer: the serializer that should be used to deserialize the entry
    :param stream: the gRPC stream
    :return: one or more deserialized MapEntry instances
    """
    async for item in stream:
        return _entry_deserializer(serializer, item)
    raise StopAsyncIteration


async def _entry_producer_from_list(serializer: Serializer, the_list: list[Any]) -> MapEntry[K, V]:  # type: ignore
    if len(the_list) == 0:
        raise StopAsyncIteration
    for item in the_list:
        the_list.pop(0)
        return _entry_deserializer(serializer, item)


class _ListAsyncIterator(abc.ABC, AsyncIterator[T]):
    def __init__(
        self,
        serializer: Serializer,
        the_list: list[T],
        next_producer: Callable[[Serializer, list[T]], Awaitable[T]],
    ) -> None:
        super().__init__()
        # A function that may be called to produce a series of results
        self._next_producer = next_producer

        # the Serializer that should be used to deserialize results
        self._serializer = serializer

        # the gRPC stream providing results
        self._the_list = the_list

    def __aiter__(self) -> AsyncIterator[T]:
        return self

    def __anext__(self) -> Awaitable[T]:
        return self._next_producer(self._serializer, self._the_list)


# noinspection PyProtectedMember
class StreamHandler:
    # noinspection PyTypeChecker
    def __init__(
        self,
        session: Session,
        request_factory: RequestFactoryV1,
        events_manager: _MapEventsManagerV1[K, V],
    ):
        self._debug: str = os.environ.get("COHERENCE_MESSAGING_DEBUG", "off")
        self._session: Session = session
        self._channel = session.channel
        self._reconnect_timeout: float = session.options.session_disconnect_timeout_seconds
        self._proxy_stub = ProxyServiceStub(session.channel)

        self._request_factory: RequestFactoryV1 = request_factory
        self._events_manager: _MapEventsManagerV1[K, V] = events_manager
        self._stream: Optional[StreamStreamMultiCallable] = None
        self._observers: dict[int, ResponseObserver] = dict()
        self._background_tasks: Set[Task[Any]] = set()
        self._closed: bool = False
        self._expiry = UNVERIFIED
        self._ensure_lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()
        self._write_task: Optional[Task[None]] = None

        self._destroying = False
        self._on_disconnect = events_manager._disconnect
        self._on_reconnect = events_manager._reconnect
        session.on(SessionLifecycleEvent.DISCONNECTED, self._on_disconnect)
        session.on(SessionLifecycleEvent.RECONNECTED, self._on_reconnect)

    def _detach(self) -> None:
        self._session._emitter.off(SessionLifecycleEvent.DISCONNECTED.value, self._on_disconnect)
        self._session._emitter.off(SessionLifecycleEvent.RECONNECTED.value, self._on_reconnect)

    def _retire(self) -> None:
        self._expiry = UNVERIFIED
        if self._events_manager._closed and not self._closed:
            self._closed = True
            self._detach()
        for task in self._background_tasks:
            if task is not asyncio.current_task():
                task.cancel()
        if self._stream is not None:
            self._stream.cancel()
            self._stream = None
        if self._write_task is not None:
            self._write_task.cancel()
        for observer in list(self._observers.values()):
            observer._err(ConnectionError("Cache stream closed"))
        self._observers.clear()

    def _log_message(self, message: Any, send: bool = True) -> None:
        debug: str = self._debug

        if debug != sys.intern("off"):
            session_id = self._session.session_id
            prefix: str = f"c.m.d SND [{session_id}] -> " if send else f"c.m.d RCV [{session_id}] <- "
            if debug == sys.intern("on"):
                COH_LOG.debug(prefix + textwrap.shorten(MessageToJson(message=message, indent=None), 256))
            elif debug == sys.intern("full"):
                COH_LOG.debug(prefix + MessageToJson(message=message, indent=None))

    @property
    async def stream(self) -> StreamStreamMultiCallable:
        await self._ensure_stream()

        return self._stream

    # noinspection PyUnresolvedReferences
    async def close(self) -> None:
        self._expiry = UNVERIFIED
        if self._closed:
            return
        self._closed = True
        self._detach()
        for observer in list(self._observers.values()):
            observer._err(ConnectionError("Cache stream closed"))
        self._observers.clear()

        tasks: Set[Task[Any]] = set(self._background_tasks)
        if self._write_task is not None:
            tasks.add(self._write_task)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

        if self._stream is not None:
            self._stream.cancel()
            self._stream = None

    async def _ensure_stream(self) -> StreamStreamMultiCallable:
        if self._stream is None:
            async with self._ensure_lock:
                if self._closed:
                    raise ConnectionError("Cache stream closed")
                if self._stream is None:
                    generation = self._events_manager._generation
                    stream = self._proxy_stub.subChannel(wait_for_ready=self._session._ready_enabled)

                    try:
                        response = await _initialize_subchannel(self._session, stream)
                        if self._closed or generation != self._events_manager._generation:
                            raise ConnectionError("Cache stream closed")
                    except BaseException:
                        stream.cancel()
                        raise
                    self._expiry = CacheServiceInfo._v1(
                        response.init.proxyMemberUuid, self._session.options.verified_v1_expiry
                    )
                    self._stream = stream
                    # A reader belongs to exactly one stream. An old reader may
                    # still be unwinding when the replacement handshake finishes.
                    task = asyncio.create_task(self.handle_response(stream))
                    self._background_tasks.add(task)
                    task.add_done_callback(self._background_tasks.discard)

        return self._stream

    # noinspection PyUnresolvedReferences
    async def send_proxy_request(self, proxy_request: ProxyRequest) -> None:
        if proxy_request.id not in self._observers:
            # A terminal response or retirement already woke this observer.
            return
        stream: StreamStreamMultiCallable = await self.stream

        async def write() -> None:
            # A queued continuation can be closed while the write lock is held.
            observer = self._observers.get(proxy_request.id)
            if observer is None:
                return
            # A nonzero TTL is bound to the exact Init that admitted it.
            # Recheck after waiting for the write lock, before sending bytes.
            if (
                isinstance(observer, UnaryDispatcher)
                and observer._expiry is not None
                and observer._expiry is not self._expiry
            ):
                raise ConnectionError("CacheService expiry qualification changed before dispatch")
            if self._closed or stream is not self._stream:
                raise ConnectionError("Cache stream closed")
            self._log_message(proxy_request)
            await stream.write(proxy_request)

        # Cancelling a gRPC write cancels the whole subchannel. Once a write
        # starts, let it finish and retain the lock even if its caller leaves.
        await self._write_lock.acquire()
        self._write_task = asyncio.create_task(write())
        self._write_task.add_done_callback(self._write_finished)
        await asyncio.shield(self._write_task)

    def _write_finished(self, task: Task[None]) -> None:
        self._write_task = None
        self._write_lock.release()
        if not task.cancelled():
            task.exception()  # Retrieve errors even if the caller was cancelled.

    def register_observer(self, observer: ResponseObserver) -> None:
        if self._closed:
            raise ConnectionError("Cache stream closed")
        manager = self._events_manager
        if isinstance(manager, _MapEventsManagerV1) and not manager._ready.is_set():
            if asyncio.current_task() is not manager._recovery:
                raise ConnectionError("Cache stream recovering")
        assert observer.id not in self._observers

        self._observers[observer.id] = observer

    def deregister_observer(self, observer: ResponseObserver) -> None:
        self._observers.pop(observer.id, None)

    async def handle_response(self, stream: StreamStreamMultiCallable) -> None:
        while not self._closed and stream is self._stream:
            try:
                # noinspection PyUnresolvedReferences
                response = await stream.read()
                if self._closed or stream is not self._stream:
                    return
                if response is grpc.aio.EOF:
                    self._events_manager._lost()
                    return
                response_id = response.id

                self._log_message(response, False)

                if response_id == 0:
                    await self.handle_zero_id_response(response)
                    continue

                observer = self._observers.get(response_id)
                if observer is None or response.HasField("heartbeat"):
                    continue
                if response.HasField("message"):
                    named_cache_response = NamedCacheResponse()
                    try:
                        if not response.message.Unpack(named_cache_response):
                            raise ValueError("Invalid named cache response")
                        observer._next(named_cache_response)
                    except Exception as error:
                        self.deregister_observer(observer)
                        observer._err(error)
                elif response.HasField("error"):
                    self.deregister_observer(observer)
                    observer._err(Exception(response.error.message))
                elif response.HasField("complete"):
                    self.deregister_observer(observer)
                    observer._done()
                elif isinstance(observer, UnaryDispatcher):
                    # Init is consumed during the handshake, before this reader starts.
                    self.deregister_observer(observer)
                    observer._err(ValueError("Unexpected unary cache response envelope"))
            except (asyncio.CancelledError, grpc.aio.AioRpcError) as error:
                if not self._closed and stream is self._stream:
                    COH_LOG.warning("Cache stream interrupted: %s", error)
                    self._events_manager._lost()
                return

    # noinspection PyUnresolvedReferences
    async def handle_zero_id_response(self, response: ProxyResponse) -> None:
        if response.HasField("message"):
            named_cache_response = NamedCacheResponse()
            response.message.Unpack(named_cache_response)
            response_type = named_cache_response.type
            if response_type == ResponseType.Message:
                return
            elif response_type == ResponseType.MapEvent:
                if named_cache_response.cacheId != self._request_factory.cache_id:
                    return
                event_response = MapEventMessage()
                named_cache_response.message.Unpack(event_response)

                if event_response.id == 0:
                    # v0 map event received - drop on the floor
                    return

                try:
                    await self._events_manager._deliver(event_response)
                except Exception as e:
                    COH_LOG.warning("Unhandled Event Message: %s", e)
                    self._events_manager._lost()
            elif response_type == ResponseType.Destroyed:
                if self._events_manager._named_map.cache_id == named_cache_response.cacheId:
                    self._events_manager._emitter.emit(
                        MapLifecycleEvent.DESTROYED.value, self._events_manager._named_map.name
                    )
            elif response_type == ResponseType.Truncated:
                if self._events_manager._named_map.cache_id == named_cache_response.cacheId:
                    self._events_manager._emitter.emit(
                        MapLifecycleEvent.TRUNCATED.value, self._events_manager._named_map.name
                    )


class OperationNotSupportedError(Exception):
    """The selected transport or server does not support the requested operation."""

    pass
