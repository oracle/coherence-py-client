# Copyright (c) 2026, 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Batch a single filtered stream or navigate independent server queries."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import aclosing
from copy import deepcopy
from typing import Generic, TypeVar

import grpc

from ._repair import _validate_predicate
from .comparator import Comparator
from .filter import Filter, Filters, _PageFilter
from .util import QueryIterator

T = TypeVar("T")
_MAX_INT = (1 << 31) - 1


def _size(size: int) -> int:
    if type(size) is not int or not 1 <= size <= _MAX_INT:
        raise ValueError("Page size must be a positive Java int")
    return size


class _Batches(QueryIterator[list[T]]):
    """Keep a short batch only when the source allows it. Closing discards it."""

    def __init__(self, size: int, rows: QueryIterator[T]):
        self._size = size
        self._rows = rows
        self._closed = False
        self._error: Exception | None = None

    async def aclose(self) -> None:
        if not self._closed:
            self._closed = True
            self._error = None
            await self._rows.aclose()

    async def __anext__(self) -> list[T]:
        if self._closed:
            raise StopAsyncIteration
        if self._error is not None:
            error = self._error
            await self.aclose()
            raise error
        batch: list[T] = []
        try:
            while len(batch) < self._size:
                batch.append(await anext(self._rows))
        except StopAsyncIteration:
            if self._closed or not batch:
                raise
        except (asyncio.CancelledError, TimeoutError):
            await self.aclose()
            raise
        except Exception as error:
            if (
                not batch
                or not self._rows._retain_partial_batch
                or isinstance(error, grpc.aio.AioRpcError)
                and error.code() in (grpc.StatusCode.CANCELLED, grpc.StatusCode.DEADLINE_EXCEEDED)
            ):
                await self.aclose()
                raise
            self._error = error
        return batch


class QueryPager(Generic[T]):
    """Zero-based filtered pages. gRPC requires Coherence fixes #228 and #248.

    Create with a cache's entry_pager, key_pager or value_pager. Each request
    reads the current data. Writes, partition transfers and ties can shift rows.
    Only one request can be in progress. Failure leaves the position unchanged.
    """

    def __init__(
        self,
        query: Callable[[Filter, Comparator | None], Awaitable[QueryIterator[T]]],
        size: int,
        predicate: Filter | None,
        order: Comparator | None,
    ):
        self._query = query
        self._configure(size, predicate, order)

    def _configure(self, size: int, predicate: Filter | None, order: Comparator | None) -> None:
        self._size = _size(size)
        if order is not None and not isinstance(order, Comparator):
            raise TypeError("Expected a comparator")
        predicate = Filters.always() if predicate is None else predicate
        memo: dict[int, object] = {}
        _validate_predicate(predicate, memo)
        self._predicate = deepcopy(predicate, memo)
        self._order = deepcopy(order)
        self._closed = False
        self._position = -1
        self._done = self._busy = False

    async def aclose(self) -> None:
        """Stop navigation. A request already on the wire can finish but cannot commit a page."""
        self._closed = True

    def _check_open(self) -> None:
        if self._closed:
            raise RuntimeError("Query pager closed")

    async def _read(self, number: int) -> list[T]:
        limit = _PageFilter(self._predicate, self._size, number, self._order)
        result: list[T] = []
        async with aclosing(await self._query(limit, self._order)) as rows:
            async for row in rows:
                if len(result) == self._size:
                    raise ValueError("Server exceeded page size")
                result.append(row)
        return result

    async def page(self, number: int) -> list[T]:
        """Read a specific page, even after reaching the end. Zero restarts navigation."""
        self._check_open()
        if self._busy:
            raise RuntimeError("Page request already active")
        if type(number) is not int or not 0 <= number < _MAX_INT // self._size:
            raise ValueError("Page outside Java offset range")
        self._busy = True
        try:
            result = await self._read(number)
            self._check_open()
            self._position = number
            self._done = len(result) < self._size
            return result
        finally:
            self._busy = False

    async def next(self) -> list[T]:
        """Start at zero. After a short page return an empty list until explicit navigation."""
        self._check_open()
        if self._done and not self._busy:
            return []
        return await self.page(self._position + 1)

    async def previous(self) -> list[T]:
        """Read the preceding page. Raises ValueError at or before page zero."""
        return await self.page(self._position - 1)
