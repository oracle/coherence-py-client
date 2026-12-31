# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Bounded local subscriptions to committed continuous query results."""

from __future__ import annotations

import asyncio
import inspect
from collections import deque
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Generic, Self, TypeVar

from ._repair import ViewCapacityError, _value_frame

if TYPE_CHECKING:
    from .view import _ViewBase

K = TypeVar("K")
E = TypeVar("E")


class ViewChangeKind(StrEnum):
    """Membership transitions and image boundaries."""

    INSERT = "insert"
    UPDATE = "update"
    DELETE = "delete"
    RESET = "reset"
    SYNCHRONIZED = "synchronized"


@dataclass(frozen=True, slots=True)
class ViewChange(Generic[K, E]):
    """A detached change to the local result.

    Inserts include new, deletes include old, updates include both. A present
    value can be None. Key views omit both values. Markers have no key.
    """

    kind: ViewChangeKind
    generation: int
    key: K | None = None
    old: E | None = None
    new: E | None = None


@dataclass(frozen=True, slots=True)
class _Notice:
    kind: ViewChangeKind
    generation: int
    key: bytes | None = None
    old: bytes | None = None
    new: bytes | None = None

    @property
    def size(self) -> int:
        return len(self.key or b"") + len(self.old or b"") + len(self.new or b"")


class ViewSubscription(AsyncIterator[ViewChange[K, E]]):
    """One independent consumer of a view's committed changes.

    Enter the async context or request the first item to start. Use the
    context manager for deterministic cleanup on early exit. Cancelling
    a pending read also detaches this subscription.
    """

    def __init__(
        self,
        view: _ViewBase[K, Any],
        max_pending: int | None,
        max_bytes: int | None,
        *,
        key: K | None = None,
        match: Callable[..., bool] | None = None,
        staging_pending: int | None = None,
        staging_bytes: int | None = None,
    ) -> None:
        if key is not None and match is not None:
            raise ValueError("Specify either key or match")
        if match is not None and not callable(match):
            raise TypeError("Expected a local change predicate")
        self._key = view._query._identity(key) if key is not None else None
        self._match = match
        self._view = view
        self._limit = view._max_entries + 2 if max_pending is None else max_pending
        self._budget = view._max_bytes if max_bytes is None else max_bytes
        if any(type(n) is not int or n < 1 for n in (self._limit, self._budget)):
            raise ValueError("View change limits must be positive integers")
        self._stage: deque[_Notice] = deque()
        self._stage_size = 0
        self._stage_limit = staging_pending
        self._stage_budget = staging_bytes
        self._drain_handle: asyncio.Handle | None = None
        if staging_pending is not None or staging_bytes is not None:
            if match is None or any(type(n) is not int or n < 1 for n in (staging_pending, staging_bytes)):
                raise ValueError("Staging needs a match predicate and two positive staging limits")
        self._queue: deque[_Notice] = deque()
        self._bytes = 0
        self._wake = asyncio.Event()
        self._started = False
        self._closed = False
        self._reading = False
        self._error: BaseException | None = None

    @property
    def closed(self) -> bool:
        """Whether this consumer is detached."""
        return self._closed

    def _start(self) -> None:
        if self._started or self._closed:
            return
        self._view._subscribe(self)
        self._started = True

    def _clear(self) -> None:
        if self._drain_handle is not None:
            self._drain_handle.cancel()
            self._drain_handle = None
        self._stage.clear()
        self._stage_size = 0
        self._queue.clear()
        self._bytes = 0

    def _finish(self, error: BaseException | None = None) -> None:
        if not self._closed:
            self._closed = True
            self._error = error
            self._view._subscriptions.discard(self)
            self._clear()
            self._wake.set()

    def _matches(self, key: bytes, value: bytes | None) -> bool:
        # Decode again for each side and for delivery. Callbacks can mutate their arguments.
        assert self._match is not None
        query = self._view._query
        decoded = query.event_key(key)[0]
        if self._view._keys_only:
            result = self._match(decoded)
        else:
            result = self._match(decoded, query._serializer.deserialize(value) if value is not None else None)
        if type(result) is not bool:
            if inspect.iscoroutine(result):
                result.close()
            raise TypeError("Local change predicate must return a synchronous bool")
        return result

    def _current(self, generation: int) -> bool:
        return not self._closed and self._view.ready and self._view._generation == generation

    def _filter(self, item: _Notice, key: bytes) -> _Notice | None:
        before = item.kind != ViewChangeKind.INSERT and self._matches(key, item.old)
        if not self._current(item.generation):
            return None
        after = item.kind != ViewChangeKind.DELETE and self._matches(key, item.new)
        if before and after:
            return item
        if before:
            return _Notice(ViewChangeKind.DELETE, item.generation, key, old=item.old)
        if after:
            return _Notice(ViewChangeKind.INSERT, item.generation, key, new=item.new)
        return None

    def _offer(self, item: _Notice) -> None:
        if not self._current(item.generation):
            return
        if self._stage_limit is None:
            self._select(item)
            return
        assert self._stage_budget is not None
        if len(self._stage) >= self._stage_limit or self._stage_size + item.size > self._stage_budget:
            self._finish(ViewCapacityError("View change staging capacity exceeded"))
            return
        self._stage.append(item)
        self._stage_size += item.size
        if self._drain_handle is None:
            self._drain_handle = asyncio.get_running_loop().call_soon(self._drain)

    def _drain(self) -> None:
        # No caller code during publication. A reset discards both queues and
        # cancels this handle even if the current predicate causes the gap.
        handle = self._drain_handle
        for _ in range(64):
            if self._drain_handle is not handle:
                return
            if not self._stage:
                self._drain_handle = None
                return
            item = self._stage.popleft()
            self._stage_size -= item.size
            self._select(item)
        if self._drain_handle is handle:
            self._drain_handle = asyncio.get_running_loop().call_soon(self._drain)

    def _select(self, item: _Notice) -> None:
        if item.kind == ViewChangeKind.SYNCHRONIZED:
            self._push(item)
            return
        key = item.key
        assert key is not None
        if not self._current(item.generation) or (self._key is not None and key != self._key):
            return
        if self._match is None:
            self._push(item)
            return
        try:
            selected = self._filter(item, key)
        except (Exception, asyncio.CancelledError) as error:
            if self._current(item.generation):
                self._finish(error)
            return
        if selected is not None and self._current(item.generation):
            self._push(selected)

    def _push(self, item: _Notice) -> None:
        if self._closed:
            return
        if len(self._queue) >= self._limit or self._bytes + item.size > self._budget:
            self._finish(ViewCapacityError("View change subscription capacity exceeded"))
            return
        self._queue.append(item)
        self._bytes += item.size
        self._wake.set()

    def _reset(self) -> None:
        self._clear()
        self._push(_Notice(ViewChangeKind.RESET, self._view._generation))

    def _replay(self) -> None:
        generation = self._view._generation
        for key, row in self._view._image.items():
            self._offer(_Notice(ViewChangeKind.INSERT, generation, key, new=_value_frame(row)))
            if not self._current(generation):
                return
        self._offer(_Notice(ViewChangeKind.SYNCHRONIZED, generation))

    def _decode(self, item: _Notice) -> ViewChange[K, E]:
        query = self._view._query
        key = query.event_key(item.key)[0] if item.key is not None else None
        old: E | None = query._serializer.deserialize(item.old) if item.old is not None else None
        new: E | None = query._serializer.deserialize(item.new) if item.new is not None else None
        return ViewChange(item.kind, item.generation, key, old, new)

    async def __anext__(self) -> ViewChange[K, E]:
        if self._reading:
            raise RuntimeError("Only one pending read per view subscription is allowed")
        self._reading = True
        try:
            self._start()
            while not self._closed:
                if not self._queue:
                    self._wake.clear()
                    await self._wake.wait()
                    continue
                item = self._queue.popleft()
                self._bytes -= item.size
                change = self._decode(item)
                # A custom decoder may have synchronously retired the generation.
                if not self._closed and (
                    item.kind == ViewChangeKind.RESET or item.generation == self._view._generation
                ):
                    return change
            if self._error is not None:
                error, self._error = self._error, None
                raise error.with_traceback(None)
            raise StopAsyncIteration
        except BaseException:
            self._finish()
            raise
        finally:
            self._reading = False

    async def close(self) -> None:
        """Discard pending changes and wake a waiting consumer. The view remains active."""
        self._finish()

    async def aclose(self) -> None:
        """Close this asynchronous iterator."""
        await self.close()

    async def __aenter__(self) -> Self:
        self._start()
        return self

    async def __aexit__(self, *args: object) -> None:
        await self.close()
