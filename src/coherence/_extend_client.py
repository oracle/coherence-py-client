# Copyright (c) 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Session and NamedCache adapters for the negotiated loopback POF profile."""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Callable, Never, TypeVar, cast

from pymitter import EventEmitter

from . import _extend, _extend_wire
from .client import CacheOptions, NamedCache, OperationNotSupportedError, Options, Session, _pre_call_session
from .event import MapLifecycleEvent, SessionLifecycleEvent
from .pof import PofFrame
from .transport import _BASIC, SessionCapabilities, Transport

K = TypeVar("K")
V = TypeVar("V")


def _unsupported(*args: object, **kwargs: object) -> Never:
    raise OperationNotSupportedError("Operation unavailable on the loopback Extend POF profile")


async def _unavailable(*args: object, **kwargs: object) -> Never:
    raise OperationNotSupportedError("Operation unavailable on the loopback Extend POF profile")


def _emit(emitter: EventEmitter, name: str, *args: str) -> None:
    # A callback must not mask a failed write or prevent the other handles retiring.
    try:
        emitter.emit(name, *args)
    except (Exception, asyncio.CancelledError):
        logging.getLogger("coherence").exception("Extend lifecycle callback failed")


class ExtendSession(Session):
    def __init__(self, options: Options, connection: _extend.Session):
        self._init_session(options, connection._codec)
        self._connection = connection
        connection.on_retire = self._retire

    @classmethod
    async def open(cls, options: Options) -> ExtendSession:
        endpoint = options.extend
        if endpoint is None:
            raise ValueError("Missing Extend endpoint")
        connection = await _extend.Session.connect(
            endpoint.port, options.pof_context, request_timeout=options.request_timeout_seconds
        )
        return cls(options, connection)

    @property
    def capabilities(self) -> SessionCapabilities:
        return SessionCapabilities(
            Transport.EXTEND,
            frozenset() if self.closed else _BASIC,
            extend_messaging_version=_extend_wire.MESSAGING,
            extend_cache_service_version=_extend_wire.SERVICE,
            extend_named_cache_version=_extend_wire.CACHE,
        )

    @property
    def channel(self) -> Never:
        _unsupported()

    def __str__(self) -> str:
        return f"Session(id={self.session_id}, transport=extend, closed={self.closed}, address={self.options.address})"

    def on(
        self, event: MapLifecycleEvent | SessionLifecycleEvent, callback: Callable[[str], None] | Callable[[], None]
    ) -> None:
        if event not in (MapLifecycleEvent.RELEASED, SessionLifecycleEvent.CONNECTED, SessionLifecycleEvent.CLOSED):
            _unsupported()
        super().on(event, callback)

    @_pre_call_session
    async def get_cache(self, name: str, cache_options: CacheOptions | None = None) -> NamedCache[K, V]:
        if cache_options is not None and (
            cache_options.default_expiry != 0 or cache_options.near_cache_options is not None
        ):
            raise OperationNotSupportedError("Extend requires default expiry and no near cache")
        # ensure() serializes channel acquisition and release. Publish without
        # another suspension so aliases share the very same handle.
        channel = await self._connection.ensure(name)
        if self.closed:
            raise RuntimeError("Session has been closed.")
        current = self._caches.get(name)
        if current is None:
            current = _ExtendCache(self, name, channel, cache_options)
            self._caches[name] = current
        elif current.options != cache_options:
            raise ValueError("A cache with the same name already exists with different CacheOptions")
        return current

    def _released(self, cache: _ExtendCache[Any, Any]) -> None:
        if self._caches.get(cache.name) is cache:
            del self._caches[cache.name]
            _emit(self._emitter, MapLifecycleEvent.RELEASED.value, cache.name)
            _emit(cache._emitter, MapLifecycleEvent.RELEASED.value, cache.name)

    def _retire(self) -> None:
        if self.closed:
            return
        self._closed = True
        self._connection.on_retire = None
        _emit(self._emitter, SessionLifecycleEvent.CLOSED.value)
        for cache in tuple(self._caches.values()):
            self._released(cast(_ExtendCache[Any, Any], cache))

    async def close(self) -> None:
        async with self._close_lock:
            self._retire()
            await self._connection.close()

    get_queue = _unavailable
    get_paged_queue = _unavailable
    get_deque = _unavailable
    get_topic = _unavailable


class _ExtendCache(NamedCache[K, V]):
    def __init__(self, owner: ExtendSession, name: str, channel: _extend.Cache, options: CacheOptions | None):
        self._owner = owner
        self._name = name
        self._channel = channel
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

    async def get(self, key: K) -> V | None:
        return await self.get_or_default(key)

    async def get_or_default(self, key: K, default_value: V | None = None) -> V | None:
        frame = await self._channel.lookup(key)
        return default_value if frame is None else self._decode(frame)

    async def contains_key(self, key: K) -> bool:
        return await self._channel.lookup(key) is not None

    async def put(self, key: K, value: V, ttl: int | None = None) -> V | None:
        if ttl is not None and (type(ttl) is not int or ttl != 0):
            raise OperationNotSupportedError("Extend requires default expiry")
        return self._decode(await self._channel.put(key, value))

    async def remove(self, key: K) -> V | None:
        return self._decode(await self._channel.remove(key))

    async def release(self) -> None:
        if not self.released:
            await self._channel.release()
            self._owner._released(self)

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
