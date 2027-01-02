# Copyright (c) 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Demand-driven native partial results. A paused iterator owns no connection lock."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from typing import Any, TypeVar

from ._extend_operations import Page
from .util import QueryIterator

T = TypeVar("T")


class Rows(QueryIterator[T]):
    # A failed continuation may already have retired the physical channel.
    _retain_partial_batch = False

    def __init__(
        self,
        first: Page,
        deadline: float,
        fetch: Callable[[bytes], Coroutine[Any, Any, Page]],
        decode: Callable[[bytes, bytes], T],
    ):
        self._page = first
        self._index = 0
        self._deadline = deadline
        self._fetch: Callable[[bytes], Coroutine[Any, Any, Page]] | None = fetch
        self._decode = decode
        self._pending: asyncio.Task[Page] | None = None

    def _discard(self) -> None:
        self._fetch = None
        self._page = Page([], None)

    async def aclose(self) -> None:
        self._discard()
        active = self._pending
        if active is not None:
            active.cancel()
            await asyncio.gather(active, return_exceptions=True)

    async def _advance(self, fetch: Callable[[bytes], Coroutine[Any, Any, Page]]) -> None:
        cookie = self._page.cookie
        assert cookie is not None
        self._pending = asyncio.create_task(fetch(cookie))
        try:
            page = await self._pending
        finally:
            self._pending = None
        # aclose may have discarded the iterator while this request completed.
        if self._fetch is not None:
            self._page = page
            self._index = 0

    async def __anext__(self) -> T:
        if self._pending is not None:
            raise RuntimeError("Concurrent Extend iteration")
        try:
            while self._fetch is not None:
                if self._index == len(self._page.rows) and self._page.cookie is None:
                    break
                if asyncio.get_running_loop().time() >= self._deadline:
                    raise TimeoutError("Extend traversal deadline expired")
                if self._index < len(self._page.rows):
                    row = self._page.rows[self._index]
                    self._index += 1
                    return self._decode(*row)
                await self._advance(self._fetch)
        except BaseException:
            self._discard()
            raise
        self._discard()
        raise StopAsyncIteration
