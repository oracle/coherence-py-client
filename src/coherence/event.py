# Copyright (c) 2022, 2027, Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

from __future__ import annotations

import asyncio
import logging
from abc import ABC, abstractmethod
from collections import deque
from collections.abc import Iterator, MutableMapping
from contextvars import Context
from copy import copy
from dataclasses import dataclass, field
from enum import Enum, unique
from inspect import isawaitable
from typing import Awaitable, Callable, ClassVar, Generic, Optional, TypeVar, cast

# noinspection PyPackageRequirements
import grpc
from pymitter import EventEmitter

import coherence.client

from . import _extend_trace
from ._repair import _validate_predicate, _validate_value_extractor
from .cache_service_messages_v1_pb2 import MapEventMessage
from .extractor import ValueExtractor
from .filter import (
    _EVENT_SELECTORS,
    AlwaysFilter,
    Filter,
    Filters,
    InKeySetFilter,
    MapEventFilter,
    SemiLiteEventFilter,
    _EncodedEventFilter,
    _EventProjection,
)
from .messages_pb2 import MapEventResponse, MapListenerRequest, MapListenerResponse
from .serialization import Serializer
from .services_pb2_grpc import NamedCacheServiceStub
from .util import RequestFactory, RequestFactoryV1, RequestIdGenerator

E = TypeVar("E")
K = TypeVar("K")
"""the type of the map entry keys."""

V = TypeVar("V")
"""the type of the map entry values."""

_LOG = logging.getLogger(__name__)


@unique
class MapEventType(Enum):
    """Enum of possible events that could raise a MapEvent."""

    ENTRY_INSERTED = "insert"
    """This event indicates that an entry has been added to the cache."""

    ENTRY_UPDATED = "update"
    """This event indicates that an entry has been updated in the cache."""

    ENTRY_DELETED = "delete"
    """This event indicates that an entry has been removed from the cache."""


@unique
class MapLifecycleEvent(Enum):
    """Enum of possible events that may be raised at different
    points of the cache lifecycle."""

    DESTROYED = "map_destroyed"
    """Raised when a storage for a given cache is destroyed
     (usually as a result of a call to NamedMap.destroy())."""

    TRUNCATED = "map_truncated"
    """Raised when a storage for a given cache is truncated
     as a result of a call to NamedMap.truncate()."""

    RELEASED = "map_released"
    """Raised when the local resources for a cache has been
    released as a result of a call to NamedMap.release().
    Entries within the cache remain untouched"""


@unique
class SessionLifecycleEvent(Enum):
    """Enum of possible events that may be raised at different
    points of the session lifecycle."""

    CONNECTED = "session_connected"
    """Raised when the session has connected."""

    DISCONNECTED = "session_disconnected"
    """Raised when the session has disconnected."""

    RECONNECTED = "session_reconnected"
    """Raised when the session has re-connected."""

    CLOSED = "session_closed"
    """Raised when the session has been closed."""


@dataclass(frozen=True, slots=True)
class _EntryEvent:
    """Data shared with the listener dispatcher without a gRPC envelope."""

    TRANSFORMED: ClassVar[int] = 2
    id: int
    filter_ids: tuple[int, ...]
    key: bytes
    new_value: bytes
    old_value: bytes
    synthetic: bool
    transformation_state: int
    priming: bool
    expired: bool
    trace: _extend_trace.Trace | None = field(default=None, repr=False)


class MapEvent(Generic[K, V]):
    """An event which indicates that the content of a map has changed:

    * an entry has been added
    * an entry has been removed
    * an entry has been changed
    """

    def __init__(
        self,
        source: coherence.client.NamedMap[K, V],
        response: MapEventResponse | MapEventMessage | _EntryEvent,
        serializer: Serializer,
    ) -> None:
        """
        Constructs a new MapEvent.
        :param source:      the event source
        :param response:    the MapListenerResponse sent from the server
        :param serializer:  the Serializer that should be used to deserialize event keys and values
        """
        self._key: Optional[K] = None
        self._new_value: Optional[V] = None
        self._old_value: Optional[V] = None
        self._id: MapEventType = self._from_event_id(response.id)
        self._name: str = source.name
        self._source: coherence.client.NamedMap[K, V] = source
        self._serializer: Serializer = serializer
        self._key_bytes: bytes = response.key
        self._trace = response.trace if isinstance(response, _EntryEvent) else None
        if isinstance(response, _EntryEvent):
            self._new_value_bytes = response.new_value
            self._old_value_bytes = response.old_value
            self._transformed = response.transformation_state == response.TRANSFORMED
        else:
            self._new_value_bytes = response.newValue
            self._old_value_bytes = response.oldValue
            self._transformed = response.transformationState == response.TRANSFORMED
        self._expired: bool | None = getattr(response, "expired", None)
        self._synthetic: bool = response.synthetic or bool(response.id & 8)
        self._priming: bool = response.priming or bool(response.id & 64)

    @property
    def extend_trace(self) -> tuple[str, str] | None:
        """The remote (traceparent, tracestate) on an Extend event, if present and valid."""
        return self._trace

    @property
    def expired(self) -> bool | None:
        """The server's expiry flag on Extend or gRPC v1, or None on gRPC v0."""
        return self._expired

    @property
    def synthetic(self) -> bool:
        """Whether the server marked this event as synthetic."""
        return self._synthetic

    @property
    def priming(self) -> bool:
        """Whether the server marked this event as an initial listener notification."""
        return self._priming

    @property
    def source(self) -> coherence.client.NamedMap[K, V]:
        """
        The source of the event.
        :return: the event source
        """
        return self._source

    @property
    def name(self) -> str:
        """
        The name of the cache from which the event originated.
        :return:  the cache name from which the event originated
        """
        return self._name

    @property
    def description(self) -> str:
        """
        Returns the event's description.
        :return: the event's description
        """
        if self.type == MapEventType.ENTRY_INSERTED:
            return "insert"
        elif self.type == MapEventType.ENTRY_UPDATED:
            return "update"
        elif self.type == MapEventType.ENTRY_DELETED:
            return "delete"
        else:
            return "unknown"

    @property
    def type(self) -> MapEventType:
        """
        The MapEventType.  This may be one of:
        * MapEventType.ENTRY_INSERTED
        * MapEventType.ENTRY_UPDATED
        * MapEventType.ENTRY_DELETED
        :return: the event type
        """
        return self._id

    def _detached(self) -> MapEvent[K, V]:
        event = copy(self)
        event._key = None
        event._new_value = None
        event._old_value = None
        return event

    @property
    def key(self) -> K:
        """
        Return the key for the entry generating the event.
        :return: the key for the entry generating the event
        """
        if self._key is None:
            self._key = self._serializer.deserialize_key(self._key_bytes)

        return self._key

    @property
    def new(self) -> Optional[V]:
        """
        Return the new value for the entry generating the event.
        :return: the new value, if any, for the entry generating the event
        """
        if self._new_value is None and self._new_value_bytes:
            self._new_value = self._serializer.deserialize(self._new_value_bytes)

        return self._new_value

    @property
    def old(self) -> Optional[V]:
        """
        Return the old value for the entry generating the event.
        :return:the old value, if any, for the entry generating the event
        """
        if self._old_value is None and self._old_value_bytes:
            self._old_value = self._serializer.deserialize(self._old_value_bytes)

        return self._old_value

    def __str__(self) -> str:
        """
        Returns a string representation of this event.
        :return: a string representation of this event
        """
        return (
            "MapEvent{"
            + str(self.type.name)
            + ", cache="
            + self.name
            + ", key="
            + str(self.key)
            + ", old="
            + str(self.old)
            + ", new="
            + str(self.new)
            + "}"
        )

    @staticmethod
    def _from_event_id(_id: int) -> MapEventType:
        """Return the MapEventType based on the on-wire value for the event."""
        if _id & ~0x4F:
            raise ValueError("Invalid map event flags")
        _id &= 7
        if _id == 1:
            return MapEventType.ENTRY_INSERTED
        elif _id == 2:
            return MapEventType.ENTRY_UPDATED
        elif _id == 3:
            return MapEventType.ENTRY_DELETED
        else:
            raise RuntimeError("Unhandled MapEventType [" + str(_id) + "]")


MapListenerCallback = Callable[[MapEvent[K, V]], Awaitable[None] | None]
"""A type alias for MapEventListener callback functions."""


class MapListener(Generic[K, V]):
    """Receive map events in arrival order on a per-cache asyncio worker.

    Callbacks may await cache operations. Synchronous registration requests server-side
    ordering where supported. The reader does not wait for user callbacks to complete.
    Keep callbacks nonblocking. A stream interruption or overflow of the 1024 pending
    events discards queued callbacks and restores subscriptions without replaying events.
    """

    _emitter: EventEmitter
    """The internal emitter used to emit events."""

    def __init__(self, synchronous: bool = False, priming: bool = False) -> None:
        """
        Constructs a new MapListener.

        :param synchronous: if True, the listener will be registered as a synchronous listener
        :param priming: if True, request the current value when registering the listener
        """
        self._synchronous: bool = synchronous
        if type(priming) is not bool or type(synchronous) is not bool:
            raise TypeError("Listener options must be booleans")
        self._priming: bool = priming
        self._emitter = EventEmitter()

    def _on(self, event: MapEventType, callback: MapListenerCallback[K, V]) -> MapListener[K, V]:
        """
        Define a callback for the specified event type.

        :param event:     the event type of interest
        :param callback:  the callback that will be invoked when the specified event has occurred
        """
        self._emitter.on(str(event.value), callback)
        return self

    def on_inserted(self, callback: MapListenerCallback[K, V]) -> MapListener[K, V]:
        """
        Defines the callback that should be invoked when an insertion event has occurred.

        :param callback:  the callback that will be invoked when an insertion event has occurred
        """
        return self._on(MapEventType.ENTRY_INSERTED, callback)

    def on_updated(self, callback: MapListenerCallback[K, V]) -> MapListener[K, V]:
        """
        Defines the callback that should be invoked when an update event has occurred.

        :param callback:  the callback that will be invoked when an update event has occurred
        """
        return self._on(MapEventType.ENTRY_UPDATED, callback)

    def on_deleted(self, callback: MapListenerCallback[K, V]) -> MapListener[K, V]:
        """
        Defines the callback that should be invoked when a deletion event has occurred.

        :param callback:  the callback that will be invoked when a deletion event has occurred
        """
        return self._on(MapEventType.ENTRY_DELETED, callback)

    def on_any(self, callback: MapListenerCallback[K, V]) -> MapListener[K, V]:
        """
        Defines the callback that should be invoked when any entry event has occurred.

        :param callback:  the callback that will be invoked when a deletion event has occurred
        """
        return self.on_deleted(callback).on_updated(callback).on_inserted(callback)

    @property
    def synchronous(self) -> bool:
        """
        :return: True if this listener is synchronous, otherwise False
        """
        return self._synchronous

    @property
    def priming(self) -> bool:
        """
        :return: True if this listener is priming, otherwise False
        """
        return self._priming


@dataclass(frozen=True, slots=True)
class ProjectedEvent(Generic[K, E]):
    """An original cache key and the results of server-side extraction.

    Old and new are None for an absent value or a null result. Expiry is
    unavailable on v0. Synthetic and priming are independent server flags.
    """

    name: str
    type: MapEventType
    key: K
    old: E | None
    new: E | None
    synthetic: bool
    priming: bool
    expired: bool | None
    extend_trace: tuple[str, str] | None = field(default=None, repr=False, compare=False)


class ProjectionSubscription(Generic[K, V]):
    """One callback registered by :meth:`NamedMap.listen_projected`."""

    def __init__(
        self, manager: _MapEventsManager[K, V], target: _EncodedEventFilter, listener: MapListener[K, V]
    ) -> None:
        self._manager = manager
        self._target = target
        self._listener = listener
        self._closed = False

    @property
    def closed(self) -> bool:
        """Whether the subscription or its backing cache is closed."""
        return self._closed or self._manager._closed

    async def close(self) -> None:
        """Remove only this callback. A rejected unsubscribe can be retried.

        Previously queued events may still arrive after close.
        """
        if not self.closed:
            await self._manager._change(self._listener, self._target, None)
            self._closed = True

    async def __aenter__(self) -> ProjectionSubscription[K, V]:
        return self

    async def __aexit__(self, *args: object) -> None:
        await self.close()


class _InternalListener(MapListener[K, V]):
    """Ordered client state updates only. Never issue an RPC from this callback."""

    _on_lite_gap: Callable[[], None] | None = None
    _frames_only: bool = False


@dataclass(frozen=True)
class _EncodedKey:
    """The original request key, retained through the last unsubscribe."""

    frame: bytes


class _ListenerOwners(MutableMapping[MapListener[K, V], bool]):
    """Strong identities, independent of application hash/equality implementations."""

    def __init__(self) -> None:
        self._entries: dict[int, tuple[MapListener[K, V], bool]] = {}

    def __getitem__(self, key: MapListener[K, V]) -> bool:
        return self._entries[id(key)][1]

    def __setitem__(self, key: MapListener[K, V], value: bool) -> None:
        self._entries[id(key)] = key, value

    def __delitem__(self, key: MapListener[K, V]) -> None:
        del self._entries[id(key)]

    def __iter__(self) -> Iterator[MapListener[K, V]]:
        return (pair[0] for pair in self._entries.values())

    def __len__(self) -> int:
        return len(self._entries)

    def copy(self) -> _ListenerOwners[K, V]:
        result: _ListenerOwners[K, V] = _ListenerOwners()
        result._entries = self._entries.copy()
        return result


class _KeySetListener(MapListener[K, V]):
    def __init__(self, owner: MapListener[K, V]) -> None:
        super().__init__(owner.synchronous, owner.priming)
        self.owner = owner
        self._emitter = owner._emitter


@dataclass
class _PrimingSet(Generic[K, V]):
    owner: MapListener[K, V]
    selector: InKeySetFilter[K]
    listener: _KeySetListener[K, V]
    frames: tuple[bytes, ...]


@dataclass
class _ListenerGroup(Generic[K, V]):
    """One wire registration shared by subscribers with the same key or encoded filter."""

    target: K | _EncodedKey | MapEventFilter[K, V] | _EncodedEventFilter
    filter_id: int
    key_frame: bytes | None = None
    listeners: _ListenerOwners[K, V] = field(default_factory=_ListenerOwners)
    request_options: tuple[bool, bool, bool] | None = None
    installed_options: tuple[bool, bool, bool] | None = None

    @property
    def options(self) -> tuple[bool, bool, bool]:
        if self.request_options is not None:
            return self.request_options
        return (
            all(self.listeners.values()),
            any(listener.synchronous for listener in self.listeners),
            any(listener.priming for listener in self.listeners),
        )


class _MapEventsManager(Generic[K, V], ABC):
    _MAX_PENDING_EVENTS = 1024
    _DEFAULT_FILTER: MapEventFilter[K, V] = MapEventFilter.from_filter(Filters.always())

    def __init__(
        self,
        named_map: coherence.client.NamedMap[K, V],
        session: coherence.Session,
        serializer: Serializer,
        emitter: EventEmitter,
    ) -> None:
        self._named_map = named_map
        self._serializer = serializer
        self._emitter = emitter
        self._map_name = named_map.name
        self._session = session
        self._key_map: dict[object, _ListenerGroup[K, V]] = {}
        self._filter_map: dict[object, _ListenerGroup[K, V]] = {}
        self._filter_id_listener_group_map: dict[int, _ListenerGroup[K, V]] = {}
        self._changes = asyncio.Lock()
        self._set_changes = asyncio.Lock()
        self._sets: dict[tuple[int, int], _PrimingSet[K, V]] = {}
        self._prime: tuple[_ListenerGroup[K, V], MapListener[K, V], list[MapEvent[K, V]]] | None = None
        self._lite_gap = False
        self._closed = False
        self._generation = 0
        self._ready = asyncio.Event()
        self._ready.set()
        self._paused = False
        self._gap_handlers: set[Callable[[], None]] = set()
        self._recovery: asyncio.Task[None] | None = None
        self._callbacks: deque[tuple[MapEvent[K, V], list[MapListener[K, V]]]] = deque()
        self._worker: asyncio.Task[None] | None = None

    @abstractmethod
    async def _send(self, group: _ListenerGroup[K, V], subscribe: bool) -> None:
        """Return only after the server acknowledges this request."""

    @abstractmethod
    def _retire_transport(self) -> None:
        """Detach the old reader before waking requests waiting for acknowledgements."""

    @abstractmethod
    async def _restore_transport(self) -> None:
        """Open a fresh stream and restore the cache identity before replay."""

    def _timeout(self) -> float:
        from . import _TIMEOUT_CONTEXT_VAR

        return _TIMEOUT_CONTEXT_VAR.get(self._session.options.request_timeout_seconds)

    async def _wait_ready(self, *, timeout: float | None = None) -> None:
        if not self._ready.is_set():
            async with asyncio.timeout(self._timeout() if timeout is None else timeout):
                while not self._ready.is_set():
                    await self._ready.wait()
        if self._closed:
            raise ConnectionError("Listener manager closed")

    def _invalidate(self) -> None:
        self._generation += 1
        self._ready.clear()
        for invalidate in tuple(self._gap_handlers):
            invalidate()
        self._prime = None
        self._callbacks.clear()
        if self._worker is not None and self._worker is not asyncio.current_task():
            self._worker.cancel()
        self._worker = None
        self._retire_transport()

    def _disconnect(self) -> None:
        if self._paused:
            return
        self._paused = True
        if self._recovery is not None:
            self._recovery.cancel()
            self._recovery = None
        self._invalidate()

    def _lost(self) -> None:
        """A stream can fail while the channel is still READY."""
        if self._closed or self._paused:
            return
        self._invalidate()
        self._start_recovery(0.05)

    def _close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._paused:
            # A view waiting for the channel must also see a terminal release.
            for invalidate in tuple(self._gap_handlers):
                invalidate()
        else:
            self._disconnect()
        self._ready.set()  # wake waiters to report closure
        self._sets.clear()
        self._key_map.clear()
        self._filter_map.clear()
        self._filter_id_listener_group_map.clear()

    def _start_recovery(self, delay: float) -> None:
        if self._recovery is None:
            # Do not inherit a short, caller-specific timeout for future subscriptions.
            self._recovery = asyncio.create_task(self._recover(delay), context=Context())

    async def _reconnect(self) -> None:
        if self._closed or self._ready.is_set():
            return
        self._paused = False
        self._start_recovery(0)
        # Bound the channel watcher's wait. Other caches must still see state changes.
        try:
            await self._wait_ready()
        except (TimeoutError, ConnectionError):
            if not self._closed:
                _LOG.warning("Subscription recovery still pending for %s", self._map_name)

    async def _recover(self, delay: float) -> None:
        task = asyncio.current_task()
        assert task is not None
        try:
            while not self._paused and not self._closed:
                if delay:
                    await asyncio.sleep(delay)
                generation = self._generation
                try:
                    async with asyncio.timeout(self._timeout()):
                        # Readiness blocks new subscriptions. Let private listeners
                        # detach while reconnecting, then serialize replay with
                        # pending changes and take a fresh snapshot of the groups.
                        await self._restore_transport()
                        async with self._changes:
                            for group in (*self._key_map.values(), *self._filter_map.values()):
                                if generation != self._generation:
                                    break
                                if isinstance(group.target, _EncodedEventFilter):
                                    self._filter_id_listener_group_map.pop(group.filter_id)
                                    group.filter_id = RequestIdGenerator.next()
                                    self._filter_id_listener_group_map[group.filter_id] = group
                                await self._send(group, True)
                            if generation == self._generation:
                                self._ready.set()
                                return
                except (Exception, asyncio.CancelledError) as error:
                    if isinstance(error, asyncio.CancelledError) and task.cancelling():
                        raise
                    _LOG.warning("Failed to restore subscriptions for %s: %s", self._map_name, error)
                    if generation == self._generation:
                        # The new stream may already own some of the subscriptions.
                        self._invalidate()
                delay = min(5.0, max(0.05, 2 * delay))
        finally:
            if self._recovery is asyncio.current_task():
                self._recovery = None

    def _has_full_listener(self) -> bool:
        # A full encoded refresh listener consumes only opaque frames. It
        # does not impose a typed value contract on encoded writes.
        return any(
            not lite and not (isinstance(listener, _InternalListener) and listener._frames_only)
            for groups in (self._key_map, self._filter_map)
            for group in groups.values()
            for listener, lite in group.listeners.items()
        )

    def _group_for_event(self, event: MapEvent[K, V]) -> Optional[_ListenerGroup[K, V]]:
        try:
            identity = self._serializer._key_identity(event._key_bytes)
        except ValueError:
            # We cannot identify which key lost coverage. Withdraw each
            # affected reader once, then continue routing by filter ID.
            readers = {
                listener
                for group in self._key_map.values()
                for listener in group.listeners
                if isinstance(listener, _InternalListener)
            }
            for reader in readers:
                if reader._on_lite_gap is not None:
                    reader._on_lite_gap()
            _LOG.warning("Cannot route an invalid listener key for %s", self._map_name)
            return None
        return self._key_map.get(identity)

    async def _deliver(self, message: MapEventResponse | MapEventMessage | _EntryEvent) -> None:
        event: MapEvent[K, V] = MapEvent(self._named_map, message, self._serializer)
        if event.priming and self._prime is not None:
            pending_group, _, pending = self._prime
            if self._serializer._key_identity(event._key_bytes) == self._serializer._key_identity(
                pending_group.key_frame or b""
            ):
                if len(pending) >= self._MAX_PENDING_EVENTS:
                    self._lost()
                    raise ConnectionError("Priming callback capacity exceeded")
                pending.append(event)
                return
        ids = message.filter_ids if isinstance(message, _EntryEvent) else message.filterIds
        groups = [self._filter_id_listener_group_map.get(i) for i in dict.fromkeys(ids)]
        # A transformed payload belongs to the selected filters. Key listeners receive the original event.
        if self._key_map and not event._transformed:
            groups.append(self._group_for_event(event))
        await self._dispatch_event(event, groups)

    async def _dispatch_event(self, event: MapEvent[K, V], groups: list[_ListenerGroup[K, V] | None]) -> None:
        generation = self._generation
        users: list[MapListener[K, V]] = []
        recipients: set[int] = set()
        for group in groups:
            if group is None:
                continue
            missing_transform = (
                isinstance(group.target, _EncodedEventFilter) and group.target.transformed and not event._transformed
            )
            for listener in tuple(group.listeners):
                if isinstance(listener, _KeySetListener):
                    listener = listener.owner
                if id(listener) in recipients:
                    continue
                if isinstance(listener, _InternalListener):
                    recipients.add(id(listener))
                    # Views use only the key and re-query even if the event was not transformed.
                    await listener._emitter.emit_async(event.type.value, event)
                elif not missing_transform:
                    recipients.add(id(listener))
                    users.append(listener)
        self._enqueue(event, users, generation)

    def _enqueue(self, event: MapEvent[K, V], users: list[MapListener[K, V]], generation: int) -> None:
        if not users or generation != self._generation:
            return
        if len(self._callbacks) >= self._MAX_PENDING_EVENTS:
            # Waiting for space here would block responses needed by the consumer.
            _LOG.error("Listener queue overflow for %s, restarting stream", self._map_name)
            self._lost()
            return
        self._callbacks.append((event, users))
        if self._worker is None:
            # Delivery can run under a subscribing or unrelated requesting
            # task. Only the event itself carries the remote trace.
            with _extend_trace.scope(None):
                self._worker = asyncio.create_task(self._dispatch_callbacks(generation))

    async def _dispatch_callbacks(self, generation: int) -> None:
        task = asyncio.current_task()
        assert task is not None
        try:
            # Stage priming events from a replacement stream until every route is acknowledged.
            if not self._ready.is_set():
                await self._ready.wait()
            while self._callbacks and self._generation == generation:
                event, listeners = self._callbacks.popleft()
                for listener in listeners:
                    for callback in listener._emitter.listeners(event.type.value):
                        if self._generation != generation:
                            return
                        try:
                            result = callback(event._detached())
                            if isawaitable(result):
                                await result
                        except (Exception, asyncio.CancelledError) as error:
                            if isinstance(error, asyncio.CancelledError) and task.cancelling():
                                raise
                            _LOG.exception("Map listener callback failed for %s", self._map_name)
        finally:
            if self._worker is asyncio.current_task():
                self._worker = None

    @classmethod
    def _normalize(cls, predicate: Optional[Filter]) -> MapEventFilter[K, V]:
        if predicate is None:
            return cls._DEFAULT_FILTER
        if isinstance(predicate, MapEventFilter):
            return predicate
        return MapEventFilter.from_filter(predicate)

    async def _listen_projected(
        self,
        extractor: ValueExtractor[V, E],
        callback: Callable[[ProjectedEvent[K, E]], Awaitable[None] | None],
        predicate: Filter | None,
    ) -> ProjectionSubscription[K, V]:
        if not callable(callback):
            raise TypeError("Expected a projection callback")
        if predicate is None:
            predicate = Filters.always()
        _validate_predicate(predicate)
        _validate_value_extractor(extractor, projection=True)
        target = _EncodedEventFilter(self._serializer.serialize_control(_EventProjection(predicate, extractor)))

        def deliver(event: MapEvent[K, V]) -> Awaitable[None] | None:
            # Decode off the response reader, using the same key validation as ordinary events.
            if not event._key_bytes or event.key is None:
                raise ValueError("Missing projected event key")
            return callback(
                ProjectedEvent(
                    event.name,
                    event.type,
                    event.key,
                    cast(E | None, event.old),
                    cast(E | None, event.new),
                    event.synthetic,
                    event.priming,
                    event.expired,
                    event.extend_trace,
                )
            )

        listener = MapListener[K, V]().on_any(deliver)
        await self._change(listener, target, False)
        return ProjectionSubscription(self, target, listener)

    async def _register_key_listener(self, listener: MapListener[K, V], key: K, lite: bool = False) -> None:
        await self._change(listener, key, lite)

    async def _remove_key_listener(self, listener: MapListener[K, V], key: K) -> None:
        await self._change(listener, key, None)

    def _event_target(self, predicate: Filter | None) -> MapEventFilter[K, V] | _EncodedEventFilter:
        if isinstance(predicate, _EVENT_SELECTORS):
            return _EncodedEventFilter(
                self._serializer.serialize_control(predicate), isinstance(predicate, SemiLiteEventFilter)
            )
        return self._normalize(predicate)

    async def _register_filter_listener(
        self, listener: MapListener[K, V], filter: Filter | _EncodedEventFilter | None, lite: bool = False
    ) -> None:
        if not isinstance(listener, MapListener):
            raise TypeError("Expected a MapListener")
        if isinstance(filter, InKeySetFilter) and listener.priming:
            await self._change_set(listener, filter, lite)
            return
        if listener.priming:
            raise ValueError("Priming requires a key or an unconditional explicit key set")
        if isinstance(filter, _EncodedEventFilter):
            await self._change(listener, filter, lite)
            return
        if isinstance(filter, SemiLiteEventFilter) and lite:
            raise ValueError("Semi-lite events require a full listener")
        await self._change(listener, self._event_target(filter), lite)

    async def _remove_filter_listener(self, listener: MapListener[K, V], filter: Optional[Filter]) -> None:
        if isinstance(filter, InKeySetFilter) and listener.priming:
            await self._change_set(listener, filter, None)
            return
        await self._change(listener, self._event_target(filter), None)

    async def _change_set(self, listener: MapListener[K, V], selector: InKeySetFilter[K], lite: bool | None) -> None:
        if lite is not None and type(selector.filter) is not AlwaysFilter:
            raise ValueError("Priming key sets require an Always predicate")
        if not isinstance(listener, MapListener):
            raise TypeError("Expected a MapListener")
        async with self._set_changes:
            identity = id(listener), id(selector)
            registration = self._sets.get(identity)
            if lite is not None and registration is None:
                if len(selector.keys) > self._MAX_PENDING_EVENTS:
                    raise ValueError("Priming key set exceeds 1024 keys")
                frames = tuple(self._serializer.serialize_keys(selector.keys))
                identities = [self._serializer._key_identity(frame) for frame in frames]
                if len(set(identities)) != len(identities) or sum(map(len, frames)) > 16 * 1024 * 1024:
                    raise ValueError("Duplicate or oversized priming key set")
                registration = _PrimingSet(listener, selector, _KeySetListener(listener), frames)
                self._sets[identity] = registration
            if registration is None:
                return
            async with asyncio.timeout(self._timeout()):
                for frame in registration.frames:
                    await self._change(registration.listener, _EncodedKey(frame), lite)
            if lite is None:
                self._sets.pop(identity, None)

    async def _discard_listener(
        self, listener: MapListener[K, V], target: MapEventFilter[K, V] | _EncodedKey | _EncodedEventFilter
    ) -> None:
        """Permanently detach a private listener, even on a failed unsubscribe or during a gap."""
        if self._closed:
            return
        if self._ready.is_set():
            try:
                await self._change(listener, target, None)
                return
            except (Exception, asyncio.CancelledError) as error:
                _LOG.warning("Could not unsubscribe private listener on %s: %s", self._map_name, error)
        async with self._changes:
            if isinstance(target, _EncodedKey):
                identity = self._serializer._key_identity(target.frame)
                groups = self._key_map
            else:
                identity = (
                    target.data
                    if isinstance(target, _EncodedEventFilter)
                    else self._serializer.serialize_control(target)
                )
                groups = self._filter_map
            group = groups.get(identity)
            if group is None or listener not in group.listeners:
                return
            del group.listeners[listener]
            if not group.listeners:
                del groups[identity]
                self._filter_id_listener_group_map.pop(group.filter_id, None)
            if self._ready.is_set():
                # Re-establish only retained groups if the server's state is uncertain.
                self._lost()

    async def _change(
        self,
        listener: MapListener[K, V],
        target: K | _EncodedKey | MapEventFilter[K, V] | _EncodedEventFilter,
        lite: bool | None,
    ) -> None:
        if not isinstance(listener, MapListener):
            raise TypeError("Expected a MapListener")
        if lite is not None and type(lite) is not bool:
            raise TypeError("Expected a boolean lite option")
        await self._wait_ready()
        # Only a single mutation may be outstanding. Event delivery never needs this lock.
        async with self._changes:
            if self._closed or not self._ready.is_set():
                raise ConnectionError("Listener stream closed")
            is_filter = isinstance(target, (MapEventFilter, _EncodedEventFilter))
            key_frame = None
            if isinstance(target, _EncodedEventFilter):
                identity: object = target.data
            elif isinstance(target, MapEventFilter):
                identity = self._serializer.serialize_control(target)
            else:
                key_frame = target.frame if isinstance(target, _EncodedKey) else self._serializer.serialize_key(target)
                identity = self._serializer._key_identity(key_frame)
            groups = self._filter_map if is_filter else self._key_map
            group = groups.get(identity)
            if group is None:
                if lite is None:
                    return
                group = _ListenerGroup(target, RequestIdGenerator.next() if is_filter else 0, key_frame)
                # Events, especially priming events, may arrive before the subscribe ACK.
                groups[identity] = group
                if is_filter:
                    self._filter_id_listener_group_map[group.filter_id] = group

            previous = group.listeners
            prime = lite is not None and listener.priming and not is_filter
            if previous.get(listener) == lite and not prime:
                return
            updated = previous.copy()
            if lite is None:
                del updated[listener]
            else:
                # Priming requires an initial value. Keep the physical route
                # full until its last priming owner departs; repeats remain lite.
                updated[listener] = lite and not listener.priming

            def forget() -> None:
                groups.pop(identity, None)
                self._filter_id_listener_group_map.pop(group.filter_id, None)

            generation = self._generation
            detached = False
            try:
                if not updated:
                    await self._send(group, False)
                    forget()
                    return

                old_options = group.options
                group.listeners = updated
                pending: list[MapEvent[K, V]] = []
                if prime:
                    self._prime = group, listener, pending
                if previous and group.options == old_options and not prime:
                    return
                # A full registration may be added over a lite one. The server
                # requires removal before it will return to lite delivery.
                if previous and not old_options[0] and group.options[0]:
                    # No event coverage between remove and re-subscribe. Retire
                    # any readers on this route until the replacement is ACKed.
                    for retained in updated:
                        if isinstance(retained, _InternalListener) and retained._on_lite_gap is not None:
                            self._lite_gap = True
                            retained._on_lite_gap()
                    group.listeners = previous
                    await self._send(group, False)
                    detached = True
                    group.listeners = updated
                if not previous or detached:
                    await self._send(group, True)
                else:
                    installed = group.installed_options or old_options
                    desired = group.options
                    if (installed[0] and not desired[0]) or (desired[1] and not installed[1] and not prime):
                        upgrade = copy(group)
                        upgrade.request_options = (installed[2], desired[1] or installed[1], False)
                        await self._send(upgrade, True)
                        group.installed_options = (False, upgrade.options[1], installed[2])
                    if prime:
                        refresh = copy(group)
                        refresh.request_options = (True, desired[1] or installed[1], True)
                        await self._send(refresh, True)
                if prime and generation == self._generation:
                    self._prime = None
                    owner = listener.owner if isinstance(listener, _KeySetListener) else listener
                    for event in pending:
                        if isinstance(owner, _InternalListener):
                            await owner._emitter.emit_async(event.type.value, event)
                        else:
                            self._enqueue(event, [owner], generation)
            except BaseException as error:
                if previous:
                    group.listeners = previous
                else:
                    # Keep the original request flags for a compensating remove.
                    forget()
                if (
                    prime
                    and self._generation == generation
                    and isinstance(error, (TimeoutError, asyncio.CancelledError))
                ):
                    # An untagged late prime cannot be assigned to a canceled owner.
                    self._lost()
                # A timed out or cancelled write can still be applied remotely.
                # Reconcile on the same stream only, before accepting another change.
                if self._generation == generation and (
                    detached or isinstance(error, (TimeoutError, asyncio.CancelledError))
                ):
                    try:
                        await self._send(group, bool(previous))
                    except Exception:
                        _LOG.exception("Failed to restore listener registration for %s", self._map_name)
                        if generation == self._generation:
                            self._lost()
                raise
            finally:
                self._prime = None
                self._lite_gap = False


class _MapEventsManagerV1(_MapEventsManager[K, V]):
    def __init__(
        self,
        named_map: coherence.client.NamedMap[K, V],
        session: coherence.Session,
        serializer: Serializer,
        emitter: EventEmitter,
        request_factory: RequestFactoryV1,
    ) -> None:
        super().__init__(named_map, session, serializer, emitter)
        self.request_factory = request_factory

    def _retire_transport(self) -> None:
        handler = self._named_map._stream_handler
        if not (self._closed and handler._destroying):
            handler._retire()

    async def _restore_transport(self) -> None:
        await self._named_map._ensure_cache()

    async def _send(self, group: _ListenerGroup[K, V], subscribe: bool) -> None:
        lite, sync, priming = group.options if subscribe else (group.installed_options or group.options)
        dispatcher, _, _ = self.request_factory.map_listener_request(
            subscribe,
            lite,
            sync,
            priming,
            key_frame=group.key_frame,
            filter=cast(Filter | _EncodedEventFilter, group.target) if group.filter_id else None,
            filter_id=group.filter_id,
        )
        # Only the completion of this proxy request confirms the change.
        await dispatcher.dispatch(self._named_map._stream_handler)
        if subscribe:
            group.installed_options = group.options


class _MapEventsManagerV0(_MapEventsManager[K, V]):
    """One event stream per cache with a distinct UID for every subscription change."""

    def __init__(
        self,
        named_map: coherence.client.NamedMap[K, V],
        session: coherence.Session,
        client: NamedCacheServiceStub,
        serializer: Serializer,
        emitter: EventEmitter,
    ) -> None:
        super().__init__(named_map, session, serializer, emitter)
        self._client = client
        self._request_factory = RequestFactory(self._map_name, session.scope, serializer)
        self._event_stream: Optional[grpc.aio.StreamStreamCall] = None
        self._reader: asyncio.Task[None] | None = None
        self._write_task: asyncio.Task[None] | None = None
        self._pending: dict[str, asyncio.Future[MapListenerResponse]] = {}
        self._stream_lock = asyncio.Lock()
        session.on(SessionLifecycleEvent.DISCONNECTED, self._disconnect)
        session.on(SessionLifecycleEvent.RECONNECTED, self._reconnect)

    def _retire_transport(self) -> None:
        if self._event_stream is not None:
            self._event_stream.cancel()
            self._event_stream = None
        if self._reader is not None:
            if self._reader is not asyncio.current_task():
                self._reader.cancel()
            self._reader = None
        if self._write_task is not None:
            self._write_task.cancel()
            self._write_task = None
        for pending in self._pending.values():
            if not pending.done():
                pending.set_exception(ConnectionError("Event stream closed"))
        self._pending.clear()

    def _close(self) -> None:
        if not self._closed:
            self._session._emitter.off(SessionLifecycleEvent.DISCONNECTED.value, self._disconnect)
            self._session._emitter.off(SessionLifecycleEvent.RECONNECTED.value, self._reconnect)
            super()._close()

    async def _restore_transport(self) -> None:
        await self._ensure_stream()

    async def _ensure_stream(self) -> grpc.aio.StreamStreamCall:
        async with self._stream_lock:
            if self._closed:
                raise ConnectionError("Listener manager closed")
            if self._event_stream is None:
                request = self._request_factory.map_event_subscribe()
                stream = self._client.events(wait_for_ready=self._session._ready_enabled)
                self._event_stream = stream
                try:
                    async with asyncio.timeout(self._timeout()):
                        await stream.write(request)
                        response = await stream.read()
                        if stream is not self._event_stream:
                            raise ConnectionError("Event stream closed during initialization")
                        self._validate(request, response)
                except BaseException:
                    if self._event_stream is stream:
                        self._retire_transport()
                    raise
                self._reader = asyncio.create_task(self._handle_response(stream))
            return self._event_stream

    @staticmethod
    def _validate(request: MapListenerRequest, response: MapListenerResponse) -> None:
        expected = "subscribed" if request.subscribe else "unsubscribed"
        if response is grpc.aio.EOF:
            raise ConnectionError("Event stream closed before acknowledgement")
        if response.HasField("error") and response.error.uid == request.uid:
            raise RuntimeError(f"Listener request rejected ({response.error.code}): {response.error.message}")
        if not response.HasField(expected) or getattr(response, expected).uid != request.uid:
            raise RuntimeError(f"Expected {expected} acknowledgement for {request.uid}")

    async def _send(self, group: _ListenerGroup[K, V], subscribe: bool) -> None:
        request = self._request_factory.map_listener_request(
            subscribe,
            (group.options if subscribe else (group.installed_options or group.options))[0],
            key_frame=group.key_frame,
            filter=cast(Filter | _EncodedEventFilter, group.target) if group.filter_id else None,
        )
        request.filterId = group.filter_id
        request.priming = (group.options if subscribe else (group.installed_options or group.options))[2]
        stream = await self._ensure_stream()
        pending = asyncio.get_running_loop().create_future()
        self._pending[request.uid] = pending
        try:
            async with asyncio.timeout(self._timeout()):
                # As on v1, cancelling a write cancels the entire stream. Let
                # an in-flight write finish before sending a compensating request.
                if self._write_task is not None:
                    await asyncio.shield(self._write_task)
                if stream is not self._event_stream:
                    raise ConnectionError("Event stream closed")
                self._write_task = asyncio.create_task(stream.write(request))
                self._write_task.add_done_callback(self._write_finished)
                await asyncio.shield(self._write_task)
                self._validate(request, await pending)
                if subscribe:
                    group.installed_options = group.options
        finally:
            self._pending.pop(request.uid, None)
            if not pending.done():
                pending.cancel()
            elif not pending.cancelled():
                pending.exception()  # A disconnect could also have interrupted the write.

    def _write_finished(self, task: asyncio.Task[None]) -> None:
        if task is self._write_task:
            self._write_task = None
        if not task.cancelled():
            task.exception()

    async def _handle_response(self, stream: grpc.aio.StreamStreamCall) -> None:
        try:
            while stream is self._event_stream:
                response = await stream.read()
                if stream is not self._event_stream or response is grpc.aio.EOF:
                    return
                if response.HasField("event"):
                    try:
                        await self._deliver(response.event)
                    except Exception:
                        _LOG.exception("Invalid map event for %s", self._map_name)
                        return
                elif response.HasField("destroyed") and response.destroyed.cache == self._map_name:
                    self._emitter.emit(MapLifecycleEvent.DESTROYED.value, self._map_name)
                elif response.HasField("truncated") and response.truncated.cache == self._map_name:
                    self._emitter.emit(MapLifecycleEvent.TRUNCATED.value, self._map_name)
                else:
                    for name in ("subscribed", "unsubscribed", "error"):
                        if response.HasField(name):
                            pending = self._pending.get(getattr(response, name).uid)
                            if pending is not None and not pending.done():
                                pending.set_result(response)
                            break
        except grpc.aio.AioRpcError as error:
            _LOG.warning("Event stream closed for %s: %s", self._map_name, error)
        finally:
            if stream is self._event_stream:
                self._lost()
