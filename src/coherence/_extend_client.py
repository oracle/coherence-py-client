# Copyright (c) 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Session and NamedCache adapters for the negotiated Extend POF profile."""

from __future__ import annotations

import asyncio
import logging
from contextlib import ExitStack
from typing import Any, AsyncIterator, Callable, Coroutine, Iterable, Never, TypeVar, cast

from pymitter import EventEmitter

from . import _extend
from . import _extend_operations as op
from . import _extend_trace as trace
from . import _extend_wire, _pof
from ._aggregate_result import aggregate_decoder
from ._extend_listeners import ExtendEvents
from ._extend_notice import EntryEvent
from ._extend_pages import ExtendPager
from ._extend_queues import Queues
from ._extend_route import Route
from ._extend_stream import Rows
from ._extend_topics import Topics
from ._pof_query import decode_record, record_mode
from ._processor_result import processor_decoder
from ._query_keys import query_keys
from .aggregator import EntryAggregator
from .client import (
    CacheOptions,
    EncodedCache,
    NamedCache,
    OperationNotSupportedError,
    Options,
    Session,
    _EmptyStream,
    _NearCacheClient,
    _pre_call_session,
)
from .comparator import Comparator, _validate_value_comparator
from .entry import MapEntry
from .event import MapLifecycleEvent, MapListener, SessionLifecycleEvent
from .extractor import ValueExtractor
from .filter import Filter, Filters, _PageFilter
from .near import _CacheMutation
from .pof import PofFrame
from .processor import EntryProcessor, ExtractorProcessor, _PreparedPut, _TimedValue
from .query import QueryPager
from .queue import NamedDeque, NamedQueue
from .serialization import PofSerializer, Serializer, _FrameSerializer
from .topic import NamedTopic
from .transport import _EXTEND, SessionCapabilities, Transport
from .util import QueryIterator, _put_value

_MAX_PENDING = 64
_MAX_PENDING_BYTES = 32 << 20
T = TypeVar("T")
K = TypeVar("K")
R = TypeVar("R")
E = TypeVar("E")
S = TypeVar("S")
V = TypeVar("V")


def _unsupported(*args: object, **kwargs: object) -> Never:
    raise OperationNotSupportedError("Operation unavailable on the Extend POF profile")


async def _unavailable(*args: object, **kwargs: object) -> Never:
    raise OperationNotSupportedError("Operation unavailable on the Extend POF profile")


def _emit(emitter: EventEmitter, name: str, *args: str) -> None:
    # A callback must not mask a failed write or prevent the other handles retiring.
    try:
        with trace.scope(None):
            emitter.emit(name, *args)
    except (Exception, asyncio.CancelledError):
        logging.getLogger("coherence").exception("Extend lifecycle callback failed")


class ExtendSession(Session):
    """A logical session retains its cache names across physical connections."""

    def __init__(self, options: Options, route: Route, connection: _extend.Session):
        self._init_session(options, connection._codec)
        self._codec = connection._codec
        self._route = route
        self._connection: _extend.Session | None = None
        self._generation = 0
        self._pending = 0
        self._pending_bytes = 0
        self._active: asyncio.Task[Any] | None = None
        self._native_topics = Topics(self)
        self._native_queues = Queues(self, route._options.verified_queues)
        self._lifecycle = False
        self._install(connection)

    @classmethod
    async def open(cls, options: Options) -> ExtendSession:
        endpoint = options.extend
        if endpoint is None:
            raise ValueError("Missing Extend endpoint")
        deadline = _extend._deadline(options.request_timeout_seconds)
        route = Route(endpoint, options.scope)
        connection = await route.connect(PofSerializer(options.pof_context), deadline)
        return cls(options, route, connection)

    def _install(self, connection: _extend.Session) -> None:
        self._connection = connection
        self._generation += 1
        connection.on_notification = self._notification
        connection.on_retire = lambda: self._lost(connection)
        if self._generation > 1:
            _emit(self._emitter, SessionLifecycleEvent.RECONNECTED.value)

    async def _notification(self, channel: _extend.Cache, message: EntryEvent | None, closed: bool) -> None:
        cache = cast("_ExtendCache[Any, Any] | None", self._caches.get(channel._name))
        if (
            channel._session is not self._connection
            or cache is None
            or channel._session._caches.get(channel._name) is not channel
        ):
            return
        if closed:
            self._released(cache, destroyed=True)
        elif message is not None:
            if message.priming:
                raise _extend_wire.ProtocolError("Unexpected priming event on an ordinary channel")
            await cache._events_manager._deliver(message)
        else:
            cache._query_epoch += 1
            cache._invalidate_near_cache()
            for reader in tuple(cache._readers.active):
                reader._reset()
            for emitter in (cache._internal_emitter, cache._emitter, self._emitter):
                _emit(emitter, MapLifecycleEvent.TRUNCATED.value, cache.name)

    def _lost(self, connection: _extend.Session) -> None:
        connection.on_retire = None
        if self._connection is connection:
            self._connection = None
            for cache in tuple(self._caches.values()):
                cast("_ExtendCache[Any, Any]", cache)._events_manager.gap()
            _emit(self._emitter, SessionLifecycleEvent.DISCONNECTED.value)

    async def _current(self, deadline: float) -> _extend.Session:
        if self._connection is not None:
            return self._connection
        connection = await self._route.connect(self._codec, deadline)
        if self.closed:
            await connection.close()
            raise ConnectionError("Extend session closed during recovery")
        self._install(connection)
        return connection

    def is_ready(self) -> bool:
        return not self.closed and self._connection is not None

    @property
    def capabilities(self) -> SessionCapabilities:
        topic_version = 1 if self._native_topics.handles else None
        if self._connection is None:
            return SessionCapabilities(
                Transport.EXTEND,
                frozenset(),
                extend_topic_service_version=topic_version,
                extend_named_topic_version=topic_version,
            )
        operations = _EXTEND
        if self._connection.cache_version >= 11:
            operations |= {"is_ready"}
        if self._connection.cache_version >= 13:
            operations |= {"continuous_aggregation"}
        return SessionCapabilities(
            Transport.EXTEND,
            operations,
            extend_messaging_version=_extend_wire.MESSAGING,
            extend_cache_service_version=self._connection.service_version,
            extend_named_cache_version=self._connection.cache_version,
            extend_endpoint=self._connection.endpoint,
            extend_generation=self._generation,
            extend_topic_service_version=topic_version,
            extend_named_topic_version=topic_version,
        )

    @property
    def channel(self) -> Never:
        _unsupported()

    def __str__(self) -> str:
        return f"Session(id={self.session_id}, transport=extend, closed={self.closed}, address={self.options.address})"

    def on(
        self, event: MapLifecycleEvent | SessionLifecycleEvent, callback: Callable[[str], None] | Callable[[], None]
    ) -> None:
        if event in (MapLifecycleEvent.TRUNCATED, MapLifecycleEvent.DESTROYED):
            self._lifecycle = True
            for cache in self._caches.values():
                cast("_ExtendCache[Any,Any]", cache)._watch()
        super().on(event, callback)

    def _require_open(self, interrupted: asyncio.CancelledError | None = None) -> None:
        if not self.closed:
            return
        if interrupted is not None:
            # Only translate cancellation of our private transport task by
            # close(). The caller's own cancellation always takes priority.
            caller = asyncio.current_task()
            if caller is not None and caller.cancelling():
                return
            if isinstance(interrupted.__cause__, _extend.UncertainWrite):
                raise interrupted.__cause__ from None
        raise ConnectionError("Extend session closed") from interrupted

    async def _run(self, deadline: float, size: int, operation: Callable[[], Coroutine[Any, Any, T]]) -> T:
        # The bound covers queued frozen operands and the active operation.
        self._require_open()
        if self._pending >= _MAX_PENDING or self._pending_bytes + size > _MAX_PENDING_BYTES:
            raise BufferError("Extend pending request limit exceeded")
        self._pending += 1
        self._pending_bytes += size
        try:
            async with asyncio.timeout_at(deadline):
                await self._lock.acquire()
            try:
                return await self._execute(deadline, operation)
            finally:
                self._lock.release()
        finally:
            self._pending -= 1
            self._pending_bytes -= size

    async def _execute(self, deadline: float, operation: Callable[[], Coroutine[Any, Any, T]]) -> T:
        self._require_open()
        if asyncio.get_running_loop().time() >= deadline:
            raise TimeoutError("Extend admission deadline expired")
        # Own the transport task so close can interrupt dialing, TLS or an
        # exchange without cancelling the caller's other work.
        task = asyncio.create_task(operation())
        self._active = task
        try:
            return await task
        except asyncio.CancelledError as error:
            self._require_open(error)
            raise
        finally:
            self._active = None

    @_pre_call_session
    async def get_cache(self, name: str, cache_options: CacheOptions | None = None) -> NamedCache[K, V]:
        if type(name) is not str or not name.strip():
            raise ValueError("Expected a cache name")
        if name in self._native_queues.reserved:
            raise OperationNotSupportedError("This name is reserved for an Extend queue")
        if cache_options is not None:
            front = cache_options.near_cache_options
            if front is not None and front.mode == "update":
                raise OperationNotSupportedError("Use invalidation or refresh for Extend near caches")
            op.expiry(cache_options.default_expiry)
        deadline = _extend._deadline(self.options.request_timeout_seconds)

        result = cast(
            "_ExtendCache[K, V]",
            await self._run(deadline, len(name.encode()), lambda: self._acquire_cache(name, cache_options, deadline)),
        )
        if result._near_cache is not None:
            async with asyncio.timeout_at(deadline):
                await result._initialize()
        return result

    async def _acquire_cache(self, name: str, cache_options: CacheOptions | None, deadline: float) -> NamedCache[K, V]:
        current = self._caches.get(name)
        if current is not None and current.options != cache_options:
            raise ValueError("A cache with the same name already exists with different CacheOptions")
        connection = await self._current(deadline)
        if current is None:
            # A cancelled local release can leave a channel behind. Close
            # exactly that channel before assigning the name to a new owner.
            await connection.release_name(name, deadline)
        await connection.ensure(name, deadline)
        if self.closed or self._caches.get(name) is not current:
            raise ConnectionError("Extend session or cache closed during acquisition")
        if current is None:
            current = _ExtendCache(self, name, cache_options)
            self._caches[name] = current
            if self._lifecycle:
                current._watch()
        return current

    def _released(self, cache: _ExtendCache[Any, Any], *, destroyed: bool = False) -> None:
        if self._caches.get(cache.name) is cache:
            del self._caches[cache.name]
            cache._destroyed = destroyed
            cache._stop_readers()
            cache._events_manager._close()
            event = MapLifecycleEvent.DESTROYED if destroyed else MapLifecycleEvent.RELEASED
            _emit(self._emitter, event.value, cache.name)
            _emit(cache._emitter, event.value, cache.name)

    async def close(self) -> None:
        async with self._close_lock:
            if self.closed:
                return
            self._closed = True
            connection, self._connection = self._connection, None
            if connection is not None:
                connection.on_retire = None
            _emit(self._emitter, SessionLifecycleEvent.CLOSED.value)
            for cache in tuple(self._caches.values()):
                self._released(cast(_ExtendCache[Any, Any], cache))
            active = self._active
            try:
                if active is not None:
                    active.cancel()
                    await asyncio.gather(active, return_exceptions=True)
            finally:
                try:
                    await asyncio.gather(self._native_topics.close(), self._native_queues.close())
                finally:
                    if connection is not None:
                        await connection.close()

    get_paged_queue = _unavailable

    async def get_queue(self, name: str) -> NamedQueue[V]:
        return await self._native_queues.get(name, deque=False)

    async def get_deque(self, name: str) -> NamedDeque[V]:
        return cast(NamedDeque[V], await self._native_queues.get(name, deque=True))

    async def get_topic(self, name: str) -> NamedTopic[V]:
        return await self._native_topics.get(name)


class _ExtendCache(_NearCacheClient[K, V]):
    _events_manager: ExtendEvents[K, V]

    def __init__(self, owner: ExtendSession, name: str, options: CacheOptions | None):
        self._owner = owner
        self._name = name
        self._options = options
        self._default_expiry = options.default_expiry if options else 0
        self._emitter = EventEmitter()
        self._internal_emitter = EventEmitter()
        self._session = owner
        self._serializer = owner._codec
        self._destroyed = False
        self._query_epoch = 0
        self._events_manager = ExtendEvents(self)
        self._init_near_cache(options, legacy_v0=False)
        self._initializing = asyncio.Lock()

    async def _initialize(self) -> None:
        # Registration serializes on the same connection as cache acquisition.
        async with self._initializing:
            self._check_active()
            if self._near_cache is not None and self._near_cache_listener is None:
                try:
                    await self._post_create()
                    self._check_active()
                except BaseException:
                    await self.release()
                    raise

    def _watch(self) -> None:
        self._events_manager.lifecycle = True
        if self._owner._connection is not None:
            self._owner._connection.watch()
        else:
            self._events_manager._lost()

    @property
    def name(self) -> str:
        return self._name

    @property
    def session(self) -> Session:
        return self._owner

    @property
    def options(self) -> CacheOptions | None:
        return self._options

    @property
    def destroyed(self) -> bool:
        return self._destroyed

    @property
    def released(self) -> bool:
        return not self.destroyed and (self._owner.closed or self._owner._caches.get(self.name) is not self)

    @property
    def cache_service_info(self) -> Never:
        _unsupported()

    def on(self, event: MapLifecycleEvent, callback: Callable[[str], None]) -> None:
        if event in (MapLifecycleEvent.DESTROYED, MapLifecycleEvent.TRUNCATED):
            self._check_active()
            self._watch()
        self._emitter.on(event.value, callback)

    def _decode(self, frame: PofFrame | None) -> V | None:
        if frame is None:
            return None
        return self._owner._serializer.deserialize(frame.data)

    def _check_active(self) -> None:
        if not self.active:
            raise RuntimeError("Extend cache released")

    def _start(self) -> float:
        self._check_active()
        return _extend._deadline(self._owner.options.request_timeout_seconds)

    async def _exchange(
        self,
        request: op.Request[T],
        deadline: float,
        previous: _extend.Cache | None = None,
        *,
        guard: Callable[[], None] | None = None,
    ) -> tuple[T, _extend.Cache]:
        owner = self._owner

        async def execute() -> tuple[T, _extend.Cache]:
            self._check_active()
            if previous is not None:
                # A cookie belongs to this physical channel, even if a
                # replacement happens to have the same numeric identifier.
                if previous._session is not owner._connection:
                    raise ConnectionError("Extend continuation lost its connection")
                channel = previous
            else:
                connection = await owner._current(deadline)
                if request.code == op.READY and connection.cache_version < 11:
                    raise OperationNotSupportedError("Cache readiness requires NamedCache 11")
                if request.code == op.CONTINUOUS and connection.cache_version < 13:
                    raise OperationNotSupportedError("Continuous aggregation requires NamedCache 13")
                channel = await connection.ensure(self.name, deadline)
            self._check_active()
            return await channel.execute(request, deadline, guard=guard), channel

        if request.mutation and request.code not in (op.INDEX, op.CONTINUOUS):
            with (
                _CacheMutation.for_frames(self, request.targets)
                if request.targets is not None
                else _CacheMutation(self, None)
            ):
                return await owner._run(deadline, len(request.fields), execute)
        return await owner._run(deadline, len(request.fields), execute)

    async def _bundle(
        self,
        deadline: float,
        live: Callable[[], list[S]],
        build: Callable[[list[S]], op.Request[T]],
        *,
        validate: Callable[[int], None] | None = None,
        mark_sent: Callable[[], None] | None = None,
    ) -> T:
        # Charge the original request to the session queue. A sealed batch
        # can only shrink, and all operands (including routing) are frozen.
        initial = live()
        if not initial:
            raise TimeoutError()
        request = build(initial)
        owner = self._owner
        deadline = min(deadline, self._start())

        async def execute() -> T:
            self._check_active()
            connection = await owner._current(deadline)
            channel = await connection.ensure(self.name, deadline)
            with ExitStack() as fences:

                def prepare() -> op.Request[T]:
                    self._check_active()
                    remaining = live()
                    if not remaining:
                        raise TimeoutError()
                    current = request if remaining == initial else build(remaining)
                    if validate is not None:
                        validate(connection.cache_version)
                    if current.mutation:
                        assert current.targets is not None
                        fences.enter_context(_CacheMutation.for_frames(self, current.targets))
                    return current

                return await channel.execute(prepare, deadline, guard=mark_sent)

        return await owner._run(deadline, len(request.fields), execute)

    async def _send(self, request: op.Request[T], deadline: float) -> T:
        value, _ = await self._exchange(request, deadline)
        return value

    async def _continuous(self, predicate: bytes, agent: bytes, action: int) -> bytes | None:
        deadline = self._start()
        fields = op.ints(1) + op.inline(predicate) + op.ints(2) + op.inline(agent)
        request = op.Request(op.CONTINUOUS, fields, op.result if action == 3 else op.ack, action=action)
        value, _ = await self._exchange(request, deadline, guard=self._check_active)
        self._check_active()
        return value

    async def _stream(
        self,
        traversal: op.Traversal,
        deadline: float,
        decode: Callable[[bytes, bytes], T],
        *,
        guard: Callable[[], None] | None = None,
    ) -> QueryIterator[T]:
        origin = trace.current()
        request = traversal.request()
        first, channel = await self._exchange(request, deadline, guard=guard)

        async def fetch(cookie: bytes) -> op.Page:
            with trace.scope(origin):
                page, _ = await self._exchange(traversal.request(cookie), deadline, channel, guard=guard)
            return page

        def project(key: bytes, value: bytes) -> T:
            # Buffered query rows can outlive their channel even on the final page.
            if guard is not None:
                guard()
            self._check_active()
            channel._check_active()
            return decode(key, value)

        return Rows(first, deadline, fetch, project if request.code == op.QUERY else decode)

    def _key(self, key: K) -> op.Key:
        return op.Key.freeze(self._owner._codec, key)

    async def _read(self, key: K) -> PofFrame | None:
        deadline = self._start()
        return await self._send(op.lookup(self._key(key)), deadline)

    async def _get_remote(self, key: K, default: V | None = None) -> V | None:
        frame = await self._read(key)
        return default if frame is None else self._decode(frame)

    async def _contains_remote(self, key: K) -> bool:
        return await self._read(key) is not None

    async def contains_entry(self, key: K, value: V) -> bool:
        deadline = self._start()
        request = op.lookup(self._key(key))
        expected = self._owner._codec.serialize(value)
        frame = await self._send(request, deadline)
        return frame is not None and frame.data == expected

    async def contains_value(self, value: V) -> bool:
        deadline = self._start()
        fields = op.ints(1) + op.binary(self._owner._codec.serialize(value))
        return await self._send(op.Request(op.CONTAINS_VALUE, fields, op.flag), deadline)

    async def is_ready(self) -> bool:
        return await self._send(op.Request(op.READY, b"", op.flag), self._start())

    async def size(self) -> int:
        return await self._send(op.Request(op.SIZE, b"", op.size), self._start())

    async def is_empty(self) -> bool:
        return await self.size() == 0

    async def clear(self) -> None:
        await self._send(op.Request(op.CLEAR, b"", op.ack), self._start())

    def encoded(self) -> EncodedCache[K]:
        self._check_active()
        return _Encoded(self)

    async def _get_all_remote(self, keys: set[K]) -> AsyncIterator[MapEntry[K, V]]:
        return await self._get_all(keys, self._owner._codec)

    async def _get_all(self, keys: set[K], codec: Serializer) -> AsyncIterator[MapEntry[K, Any]]:
        deadline = self._start()
        batch = op.keys(codec, keys, unique=False)
        if not batch:
            return _EmptyStream()
        rows = op.Traversal(codec, _extend_wire.GET_ALL, op.selection(batch), (k.frame for k in batch))
        return await self._stream(rows, deadline, lambda key, value: MapEntry._from_wire(codec, key, value))

    async def put(self, key: K, value: V, ttl: int | None = None) -> V | None:
        deadline = self._start()
        expiry = op.expiry(ttl, self._default_expiry)
        request = op.put(self._key(key), self._owner._codec.serialize(value), expiry)
        return self._decode(await self._send(request, deadline))

    async def put_all(self, map: dict[K, V], ttl: int | None = None) -> None:
        await self._put_all(map, ttl, self._owner._codec)

    async def _put_all(self, entries: dict[K, Any], ttl: int | None, codec: Serializer) -> None:
        deadline = self._start()
        request = op.put_all(codec, entries, op.expiry(ttl))
        if request is not None:
            await self._send(request, deadline)

    async def put_if_absent(self, key: K, value: V, ttl: int | None = None) -> V | None:
        deadline = self._start()
        expiry = op.expiry(ttl, self._default_expiry)
        codec = self._owner._codec
        request = op.put_if_absent(self._key(key), codec.serialize(value), expiry)
        return codec.deserialize(await self._send(request, deadline))

    async def remove(self, key: K) -> V | None:
        deadline = self._start()
        return self._decode(await self._send(op.remove(self._key(key)), deadline))

    async def remove_mapping(self, key: K, value: V) -> bool:
        deadline = self._start()
        request = op.conditional(self._key(key), self._owner._codec.serialize(value))
        return await self._send(request, deadline)

    async def replace(self, key: K, value: V) -> V | None:
        deadline = self._start()
        target = self._key(key)
        codec = self._owner._codec
        agent = op.record(479, op.inline(codec.serialize(value)))
        return codec.deserialize(await self._send(op.invoke(target, agent), deadline))

    async def replace_mapping(self, key: K, old_value: V, new_value: V) -> bool:
        deadline = self._start()
        codec = self._owner._codec
        request = op.conditional(self._key(key), codec.serialize(old_value), codec.serialize(new_value))
        return await self._send(request, deadline)

    def _processor(self, processor: EntryProcessor[R]) -> tuple[bytes, Callable[[bytes], R]]:
        if not isinstance(processor, EntryProcessor):
            raise TypeError("Expected an entry processor")
        codec = self._owner._codec
        agent = op.inline(codec.serialize_control(processor))
        return agent, processor_decoder(processor, codec)

    async def invoke(self, key: K, processor: EntryProcessor[R]) -> R | None:
        deadline = self._start()
        target = self._key(key)
        agent, decode = self._processor(processor)
        return decode(await self._send(op.invoke(target, agent), deadline))

    async def _view_write(
        self, key: K, action: EntryProcessor[Any] | _TimedValue, expiry: int, guard: Callable[[], None]
    ) -> Any:
        deadline = self._start()
        target = self._key(key)
        if isinstance(action, _TimedValue):
            # Pure proposals have no storage predicate or previous-value result.
            value = _put_value(self._owner._codec, target.frame, action)
            await self._exchange(op.put(target, value, expiry), deadline, guard=guard)
            return True
        if isinstance(action, _PreparedPut):
            if target.frame != action.key:
                raise ValueError("View target changed after preflight")
            # Send the exact processor checked during preflight, including
            # registered record bytes. Preserve its composite result shape.
            agent, decode = op.inline(action.agent), action.decode
        else:
            agent, decode = self._processor(action)
        result, _ = await self._exchange(op.invoke(target, agent), deadline, guard=guard)
        return decode(result)

    def _predicate(self, predicate: Filter | None, *, query: bool = False) -> bytes:
        if predicate is None:
            predicate = Filters.always()
        if not isinstance(predicate, Filter):
            raise TypeError("Expected a filter")
        if isinstance(predicate, _PageFilter):
            raise OperationNotSupportedError("Extend LimitFilter pages require separate anchor state")
        return self._owner._codec._serialize_predicate(predicate, query=query)

    def _selection(self, keys: Iterable[K] | None, predicate: Filter | None) -> tuple[bytes, tuple[bytes, ...] | None]:
        if keys is None:
            return op.ints(1) + op.inline(self._predicate(predicate)), None
        if predicate is not None:
            raise ValueError("Keys and filter are mutually exclusive")
        batch = op.keys(self._owner._codec, keys)
        return op.selection(batch), tuple(key.frame for key in batch)

    async def invoke_all(
        self,
        processor: EntryProcessor[R],
        keys: set[K] | tuple[K, ...] | None = None,
        filter: Filter | None = None,
    ) -> AsyncIterator[MapEntry[K, R]]:
        return await self._view_invoke_all(processor, keys, filter, None)

    async def _view_invoke_all(
        self,
        processor: EntryProcessor[R],
        keys: set[K] | tuple[K, ...] | None,
        predicate: Filter | None,
        guard: Callable[[], None] | None,
    ) -> AsyncIterator[MapEntry[K, R]]:
        deadline = self._start()
        target, frames = self._selection(keys, predicate)
        agent, decode = self._processor(processor)
        if frames == ():
            return _EmptyStream()
        code = op.INVOKE_KEYS if frames is not None else op.INVOKE_FILTER
        codec = self._owner._codec
        rows = op.Traversal(codec, code, target + op.ints(2) + agent, frames)
        return await self._stream(
            rows, deadline, lambda key, value: MapEntry._from_result(codec, key, value, decode=decode), guard=guard
        )

    async def aggregate(
        self, aggregator: EntryAggregator[R], keys: set[K] | None = None, filter: Filter | None = None
    ) -> R | None:
        deadline = self._start()
        if not isinstance(aggregator, EntryAggregator):
            raise TypeError("Expected an entry aggregator")
        codec = self._owner._codec
        mode = record_mode(aggregator, codec.format, keys)
        target, frames = self._selection(keys, filter)
        agent = codec.serialize_control(aggregator)
        decode = aggregate_decoder(agent, codec, frames) or codec.deserialize_result
        code = op.AGGREGATE_FILTER if frames is None else op.AGGREGATE_KEYS
        request = op.Request(code, target + op.ints(2) + op.inline(agent), op.result)
        result = await self._send(request, deadline)
        if mode is not None:
            return cast(R, decode_record(result, mode))
        return cast(R, decode(result))

    async def _index(
        self, extractor: ValueExtractor[T, E], add: bool, ordered: bool, comparator: Comparator | None
    ) -> None:
        deadline = self._start()
        if not isinstance(extractor, ValueExtractor) or type(ordered) is not bool:
            raise TypeError("Expected an extractor and boolean index order")
        codec = self._owner._codec
        fields = op.ints(1, _pof._TRUE) if add else b""
        fields += op.ints(2) + op.inline(codec._serialize_index(extractor))
        if ordered:
            fields += op.ints(3, _pof._TRUE)
        if comparator is not None:
            _validate_value_comparator(comparator)
            fields += op.ints(4) + op.inline(codec._serialize_comparator(comparator))
        await self._send(op.Request(op.INDEX, fields, op.ack), deadline)

    async def add_index(
        self, extractor: ValueExtractor[T, E], ordered: bool = False, comparator: Comparator | None = None
    ) -> None:
        await self._index(extractor, True, ordered, comparator)

    async def remove_index(self, extractor: ValueExtractor[T, E]) -> None:
        await self._index(extractor, False, False, None)

    async def _query(
        self,
        predicate: Filter | None,
        decode: Callable[[bytes, bytes], T],
        comparator: Comparator | None = None,
        *,
        keys_only: bool = False,
    ) -> QueryIterator[T]:
        deadline = self._start()
        if comparator is not None:
            raise OperationNotSupportedError("Use entries_by or entries_ordered for a bounded local order")
        codec = self._owner._codec
        frame = self._predicate(predicate, query=True)
        allowed = query_keys(codec, frame)
        if allowed == ():
            return _EmptyStream()
        rows = op.Traversal(codec, op.QUERY, op.ints(1) + op.inline(frame), allowed, keys_only=keys_only)
        epoch = self._query_epoch

        def check_epoch() -> None:
            if epoch != self._query_epoch:
                raise ConnectionError("Extend query invalidated by truncate")

        return await self._stream(rows, deadline, decode, guard=check_epoch)

    async def entries(
        self, filter: Filter | None = None, comparator: Comparator | None = None, by_page: bool = False
    ) -> QueryIterator[MapEntry[K, V]]:
        codec = self._owner._codec
        return await self._query(filter, lambda k, v: MapEntry._from_wire(codec, k, v, retain_value=True), comparator)

    async def _view_entries(self, filter: Filter) -> QueryIterator[MapEntry[K, V]]:
        return await self.entries(filter)

    async def _view_key_frames(self, predicate: Filter) -> QueryIterator[bytes]:
        return await self._query(predicate, lambda key, _: key, keys_only=True)

    async def _view_extract(self, processor: ExtractorProcessor[E], predicate: Filter) -> QueryIterator[MapEntry[K, E]]:
        deadline = self._start()
        codec = self._owner._codec
        frame = self._predicate(predicate, query=True)
        agent, decode = self._processor(processor)
        fields = op.ints(1) + op.inline(frame) + op.ints(2) + agent
        rows = op.Traversal(codec, op.INVOKE_FILTER, fields, query_keys(codec, frame))
        return await self._stream(rows, deadline, lambda k, v: MapEntry._from_result(codec, k, v, decode=decode))

    async def keys(self, filter: Filter | None = None, by_page: bool = False) -> QueryIterator[K]:
        return await self._query(filter, lambda key, _: self._owner._codec.deserialize_key(key), keys_only=True)

    async def values(
        self, filter: Filter | None = None, comparator: Comparator | None = None, by_page: bool = False
    ) -> QueryIterator[V]:
        return await self._query(filter, self._value, comparator)

    def _value(self, key: bytes, value: bytes) -> V:
        codec = self._owner._codec
        codec.deserialize_key(key)
        return codec.deserialize(value)

    def entry_pager(
        self, page_size: int, filter: Filter | None = None, comparator: Comparator | None = None
    ) -> QueryPager[MapEntry[K, V]]:
        codec = self._owner._codec
        return ExtendPager(
            self, page_size, filter, comparator, lambda k, v: MapEntry._from_wire(codec, k, v, retain_value=True)
        )

    def key_pager(self, page_size: int, filter: Filter | None = None) -> QueryPager[K]:
        return ExtendPager(
            self, page_size, filter, None, lambda key, _: self._owner._codec.deserialize_key(key), keys_only=True
        )

    def value_pager(
        self, page_size: int, filter: Filter | None = None, comparator: Comparator | None = None
    ) -> QueryPager[V]:
        return ExtendPager(self, page_size, filter, comparator, self._value)

    async def add_map_listener(
        self, listener: MapListener[K, V], listener_for: K | Filter | None = None, lite: bool = False
    ) -> None:
        self._check_active()
        if listener_for is None or isinstance(listener_for, Filter):
            await self._events_manager._register_filter_listener(listener, listener_for, lite)
        else:
            await self._events_manager._register_key_listener(listener, listener_for, lite)

    async def remove_map_listener(self, listener: MapListener[K, V], listener_for: K | Filter | None = None) -> None:
        self._check_active()
        if listener_for is None or isinstance(listener_for, Filter):
            await self._events_manager._remove_filter_listener(listener, listener_for)
        else:
            await self._events_manager._remove_key_listener(listener, listener_for)

    async def truncate(self) -> None:
        await self._send(op.Request(op.CLEAR, op.ints(1, _pof._TRUE), op.ack), self._start())
        self._query_epoch += 1

    async def destroy(self) -> None:
        if self.destroyed:
            return
        deadline = self._start()
        owner = self._owner

        async def destroy_channel() -> None:
            self._check_active()
            connection = await owner._current(deadline)
            channel = await connection.ensure(self.name, deadline)
            self._check_active()
            await connection.destroy(channel, deadline)
            owner._released(self, destroyed=True)

        await owner._run(deadline, 0, destroy_channel)

    async def release(self) -> None:
        if not self.active:
            return
        owner = self._owner
        owner._released(self)
        connection = owner._connection
        if connection is None:
            return
        deadline = _extend._deadline(owner.options.request_timeout_seconds)

        async def release_channel() -> None:
            if owner._connection is connection and self.name not in owner._caches:
                await connection.release_name(self.name, deadline)

        await owner._run(deadline, 0, release_channel)


class _Encoded(EncodedCache[K]):
    """Retain the typed key binding and parent handle, forwarding only value frames."""

    def __init__(self, parent: _ExtendCache[K, Any]):
        self._parent = parent
        self._cache = cast(Any, parent)
        self._serializer = _FrameSerializer(parent._owner._codec)
        near = parent._near_cache
        self._front = near if near is not None and near.options.encoded else None

    async def _get_remote(self, key: K, default: PofFrame | None = None) -> PofFrame | None:
        frame = await self._parent._read(key)
        return default if frame is None else frame

    async def _get_all_remote(self, keys: set[K]) -> AsyncIterator[MapEntry[K, PofFrame]]:
        return await self._parent._get_all(keys, self._serializer)

    async def put(self, key: K, value: PofFrame, ttl: int | None = None) -> PofFrame | None:
        cache = self._parent
        await self._before_write()
        deadline = cache._start()
        expiry = op.expiry(ttl, cache._default_expiry)
        return await cache._send(op.put(cache._key(key), self._serializer.serialize(value), expiry), deadline)

    async def put_all(self, entries: dict[K, PofFrame], ttl: int = 0) -> None:
        await self._before_write()
        await self._parent._put_all(entries, ttl, self._serializer)

    async def put_if_absent(self, key: K, value: PofFrame, ttl: int | None = None) -> PofFrame | None:
        cache = self._parent
        await self._before_write()
        deadline = cache._start()
        expiry = op.expiry(ttl, cache._default_expiry)
        request = op.put_if_absent(cache._key(key), self._serializer.serialize(value), expiry)
        return PofFrame(await cache._send(request, deadline))
