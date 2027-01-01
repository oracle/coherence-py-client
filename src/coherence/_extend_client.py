# Copyright (c) 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Session and NamedCache adapters for the negotiated Extend POF profile."""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Callable, Coroutine, Never, TypeVar, cast

from pymitter import EventEmitter

from . import _extend, _extend_wire
from ._extend_route import Route
from .client import CacheOptions, NamedCache, OperationNotSupportedError, Options, Session, _pre_call_session
from .event import MapLifecycleEvent, SessionLifecycleEvent
from .pof import Binary, PofFrame
from .serialization import PofSerializer
from .transport import _BASIC, SessionCapabilities, Transport

_MAX_PENDING = 64
_MAX_PENDING_BYTES = 32 << 20
T = TypeVar("T")
K = TypeVar("K")
V = TypeVar("V")


def _unsupported(*args: object, **kwargs: object) -> Never:
    raise OperationNotSupportedError("Operation unavailable on the Extend POF profile")


async def _unavailable(*args: object, **kwargs: object) -> Never:
    raise OperationNotSupportedError("Operation unavailable on the Extend POF profile")


def _emit(emitter: EventEmitter, name: str, *args: str) -> None:
    # A callback must not mask a failed write or prevent the other handles retiring.
    try:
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
        connection.on_retire = lambda: self._lost(connection)
        if self._generation > 1:
            _emit(self._emitter, SessionLifecycleEvent.RECONNECTED.value)

    def _lost(self, connection: _extend.Session) -> None:
        connection.on_retire = None
        if self._connection is connection:
            self._connection = None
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
        if self._connection is None:
            return SessionCapabilities(Transport.EXTEND, frozenset())
        return SessionCapabilities(
            Transport.EXTEND,
            _BASIC,
            extend_messaging_version=_extend_wire.MESSAGING,
            extend_cache_service_version=_extend_wire.SERVICE,
            extend_named_cache_version=_extend_wire.CACHE,
            extend_endpoint=self._connection.endpoint,
            extend_generation=self._generation,
        )

    @property
    def channel(self) -> Never:
        _unsupported()

    def __str__(self) -> str:
        return f"Session(id={self.session_id}, transport=extend, closed={self.closed}, address={self.options.address})"

    def on(
        self, event: MapLifecycleEvent | SessionLifecycleEvent, callback: Callable[[str], None] | Callable[[], None]
    ) -> None:
        if event != MapLifecycleEvent.RELEASED and not isinstance(event, SessionLifecycleEvent):
            _unsupported()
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
        if cache_options is not None and (
            cache_options.default_expiry != 0 or cache_options.near_cache_options is not None
        ):
            raise OperationNotSupportedError("Extend requires default expiry and no near cache")
        deadline = _extend._deadline(self.options.request_timeout_seconds)

        async def acquire() -> NamedCache[K, V]:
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
            return current

        return await self._run(deadline, len(name.encode()), acquire)

    def _released(self, cache: _ExtendCache[Any, Any]) -> None:
        if self._caches.get(cache.name) is cache:
            del self._caches[cache.name]
            _emit(self._emitter, MapLifecycleEvent.RELEASED.value, cache.name)
            _emit(cache._emitter, MapLifecycleEvent.RELEASED.value, cache.name)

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
                if connection is not None:
                    await connection.close()

    get_queue = _unavailable
    get_paged_queue = _unavailable
    get_deque = _unavailable
    get_topic = _unavailable


class _ExtendCache(NamedCache[K, V]):
    def __init__(self, owner: ExtendSession, name: str, options: CacheOptions | None):
        self._owner = owner
        self._name = name
        self._options = options
        self._emitter = EventEmitter()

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
        return False

    @property
    def released(self) -> bool:
        return self._owner.closed or self._owner._caches.get(self.name) is not self

    @property
    def cache_service_info(self) -> Never:
        _unsupported()

    def on(self, event: MapLifecycleEvent, callback: Callable[[str], None]) -> None:
        if event != MapLifecycleEvent.RELEASED:
            _unsupported()
        self._emitter.on(event.value, callback)

    def _decode(self, frame: PofFrame | None) -> V | None:
        if frame is None:
            return None
        return self._owner._serializer.deserialize(frame.data)

    def _check_active(self) -> None:
        if self.released:
            raise RuntimeError("Extend cache released")

    async def _call(self, kind: int, key: K, value: V | None = None) -> PofFrame | None:
        owner = self._owner
        self._check_active()
        deadline = _extend._deadline(owner.options.request_timeout_seconds)
        encoded = Binary(owner._codec.serialize_key(key))
        payload = (Binary(owner._codec.serialize(value)),) if kind == _extend_wire.PUT else ()

        async def invoke() -> PofFrame | None:
            self._check_active()
            connection = await owner._current(deadline)
            channel = await connection.ensure(self.name, deadline)
            self._check_active()
            return await channel.call(kind, encoded, payload, deadline)

        size = len(encoded.value) + sum(len(item.value) for item in payload)
        return await owner._run(deadline, size, invoke)

    async def get(self, key: K) -> V | None:
        return await self.get_or_default(key)

    async def get_or_default(self, key: K, default_value: V | None = None) -> V | None:
        frame = await self._call(_extend_wire.GET_ALL, key)
        return default_value if frame is None else self._decode(frame)

    async def contains_key(self, key: K) -> bool:
        return await self._call(_extend_wire.GET_ALL, key) is not None

    async def put(self, key: K, value: V, ttl: int | None = None) -> V | None:
        if ttl is not None and (type(ttl) is not int or ttl != 0):
            raise OperationNotSupportedError("Extend requires default expiry")
        return self._decode(await self._call(_extend_wire.PUT, key, value))

    async def remove(self, key: K) -> V | None:
        return self._decode(await self._call(_extend_wire.REMOVE, key))

    async def release(self) -> None:
        if self.released:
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

    # Keep optional profiles gated even for empty selections and local helpers.
    add_map_listener = _unavailable
    remove_map_listener = _unavailable
    get_all = _unavailable
    put_if_absent = _unavailable
    put_all = _unavailable
    clear = _unavailable
    destroy = _unavailable
    truncate = _unavailable
    remove_mapping = _unavailable
    replace = _unavailable
    replace_mapping = _unavailable
    contains_entry = _unavailable
    contains_value = _unavailable
    is_empty = _unavailable
    is_ready = _unavailable
    size = _unavailable
    invoke = _unavailable
    invoke_all = _unavailable
    aggregate = _unavailable
    add_index = _unavailable
    remove_index = _unavailable
    values = _unavailable
    keys = _unavailable
    entries = _unavailable
    view = _unavailable
    writable_view = _unavailable
    updating_view = _unavailable
    proposed_view = _unavailable
    key_view = _unavailable
    projected_view = _unavailable
    extracted_view = _unavailable
    reconcile = _unavailable
    entries_ordered = _unavailable
    entries_by = _unavailable
    entry_pages = _unavailable
    key_pages = _unavailable
    value_pages = _unavailable
    entry_pager = _unsupported
    key_pager = _unsupported
    value_pager = _unsupported
