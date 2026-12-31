# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.
"""Bounded one-shot backing queries, independent of a continuous view."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from typing import TYPE_CHECKING, TypeVar

from ._repair import RepairQuery
from .entry import MapEntry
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
