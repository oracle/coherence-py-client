# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.
"""Bounded one-shot backing queries, independent of a continuous view."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING, Any, TypeVar

from ._repair import RepairQuery
from .entry import MapEntry
from .extractor import ValueExtractor
from .filter import Filter, Filters

if TYPE_CHECKING:
    from .client import NamedMap

K = TypeVar("K")
V = TypeVar("V")


def limits(max_entries: int, max_bytes: int) -> None:
    if type(max_entries) is not int or type(max_bytes) is not int or min(max_entries, max_bytes) <= 0:
        raise ValueError("Query row and byte limits must be positive integers")


async def reconcile(
    cache: NamedMap[K, V],
    keys: Iterable[K],
    predicate: Filter | None,
    max_entries: int,
    max_bytes: int,
) -> tuple[MapEntry[K, V], ...]:
    from . import _TIMEOUT_CONTEXT_VAR

    limits(max_entries, max_bytes)
    if keys is None:
        raise TypeError("Expected an explicit iterable of keys")
    deadline = asyncio.get_running_loop().time() + _TIMEOUT_CONTEXT_VAR.get(
        cache.session.options.request_timeout_seconds
    )
    async with asyncio.timeout_at(deadline):
        query = RepairQuery(
            cache,
            Filters.always() if predicate is None else predicate,
            max_entries=max_entries,
            max_dirty_keys=max_entries,
            max_bytes=max_bytes,
        )
        result = await query.source_entries(keys, None)
        if asyncio.get_running_loop().time() >= deadline:
            raise TimeoutError
        return result


async def ordered(
    cache: NamedMap[K, V],
    predicate: Filter | None,
    compare: Callable[[MapEntry[K, V], MapEntry[K, V]], int] | None,
    max_entries: int,
    max_bytes: int,
    *,
    order_by: ValueExtractor[Any, Any] | None = None,
    reverse: bool = False,
) -> tuple[MapEntry[K, V], ...]:
    from contextlib import aclosing
    from functools import cmp_to_key
    from inspect import isawaitable

    from . import _TIMEOUT_CONTEXT_VAR
    from ._local_query import local_order
    from .serialization import _BulkKeys

    limits(max_entries, max_bytes)
    if compare is not None and not callable(compare):
        raise TypeError("Expected a synchronous entry comparison")
    if type(reverse) is not bool:
        raise TypeError("reverse must be a boolean")
    order = local_order(order_by) if order_by is not None else None
    codec = cache.session._serializer
    deadline = asyncio.get_running_loop().time() + _TIMEOUT_CONTEXT_VAR.get(
        cache.session.options.request_timeout_seconds
    )
    rows: list[MapEntry[K, V]] = []
    seen = _BulkKeys(codec, None)
    size = 0

    def check() -> None:
        if asyncio.get_running_loop().time() >= deadline:
            raise TimeoutError

    def detach(row: MapEntry[K, V]) -> MapEntry[K, V]:
        assert row._key_bytes is not None and row._value_bytes is not None
        return MapEntry._from_wire(codec, row._key_bytes, row._value_bytes)

    async with asyncio.timeout_at(deadline):
        async with aclosing(await cache._view_entries(Filters.always() if predicate is None else predicate)) as stream:
            async for row in stream:
                key, value = row._key_bytes, row._value_bytes
                if not key or not value:
                    raise ValueError("Incomplete query entry")
                identity = seen.check(key)
                if codec._key_identity(codec.serialize_key(row.key)) != identity:
                    raise ValueError("Non-reproducible query key")
                size += len(key) + len(value)
                if len(rows) >= max_entries or size > max_bytes:
                    raise BufferError("Complete query capacity exceeded")
                rows.append(row)
                if len(rows) % 64 == 0:
                    await asyncio.sleep(0)
        check()
        # Every callback runs after successful completion, with independent
        # decoded arguments. It cannot alter returned rows or subsequent calls.
        ordered_rows = sorted(rows, key=lambda row: row._key_bytes or b"")
        if order is not None:
            ranks = []
            for index, row in enumerate(ordered_rows):
                detached = detach(row)
                ranks.append((order(detached.key, detached.value), row))
                check()
                if index % 64 == 0:
                    await asyncio.sleep(0)
            ranks.sort(key=lambda pair: pair[0], reverse=reverse)
            ordered_rows = [row for _, row in ranks]
        elif compare is not None:

            def comparison(left: MapEntry[K, V], right: MapEntry[K, V]) -> int:
                result = compare(detach(left), detach(right))
                if isawaitable(result):
                    close = getattr(result, "close", None)
                    if close is not None:
                        close()
                    raise TypeError("Expected a synchronous comparison result")
                if type(result) is not int:
                    raise TypeError("Entry comparison must return an int")
                check()
                if result:
                    return (result > 0) - (result < 0)
                a, b = left._key_bytes or b"", right._key_bytes or b""
                return (a > b) - (a < b)

            ordered_rows.sort(key=cmp_to_key(comparison))
        await asyncio.sleep(0)
        check()
        return tuple(ordered_rows)
