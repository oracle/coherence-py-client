# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Bounded local subscriptions to committed continuous query results."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import AsyncIterator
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

    def __init__(self, view: _ViewBase[K, Any], max_pending: int | None, max_bytes: int | None) -> None:
        self._view = view
        self._limit = view._max_entries + 2 if max_pending is None else max_pending
        self._budget = view._max_bytes if max_bytes is None else max_bytes
        if any(type(n) is not int or n < 1 for n in (self._limit, self._budget)):
            raise ValueError("View change limits must be positive integers")
        self._queue: deque[_Notice] = deque()
        self._bytes = 0
        self._wake = asyncio.Event()
        self._started = False
        self._closed = False
        self._reading = False
        self._error: Exception | None = None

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
        self._queue.clear()
        self._bytes = 0

    def _finish(self, error: Exception | None = None) -> None:
        if not self._closed:
            self._closed = True
            self._error = error
            self._view._subscriptions.discard(self)
            self._clear()
            self._wake.set()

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
            self._push(_Notice(ViewChangeKind.INSERT, generation, key, new=_value_frame(row)))
            if self._closed:
                return
        self._push(_Notice(ViewChangeKind.SYNCHRONIZED, generation))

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
