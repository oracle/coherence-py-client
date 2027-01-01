# Copyright (c) 2026, Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Backing queries for continuous views. No local reads or publication of partial results."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Iterable
from contextlib import aclosing
from copy import deepcopy
from inspect import isawaitable
from typing import TYPE_CHECKING, Any, Generic, TypeVar, cast

from . import _pof
from . import filter as f
from .entry import MapEntry
from .extractor import (
    ChainedExtractor,
    IdentityExtractor,
    KeyExtractor,
    PofExtractor,
    UniversalExtractor,
    ValueExtractor,
)
from .processor import ExtractorProcessor
from .serialization import Serializer
from .transport import Transport

if TYPE_CHECKING:
    from .client import NamedMap

K = TypeVar("K")
V = TypeVar("V")

_REMOVE = f.MapEventFilter.DELETED | f.MapEventFilter.UPDATED_LEFT
_ENTER = f.MapEventFilter.INSERTED | f.MapEventFilter.UPDATED_ENTERED
_UPSERT = _ENTER | f.MapEventFilter.UPDATED_WITHIN


def _validate_extractor(extractor: object) -> None:
    """Entry extractors need the original entry. Key delegates operate on the materialized key."""
    if type(extractor) is PofExtractor:
        return
    if type(extractor) is KeyExtractor:
        extractor = extractor.extractor
    _validate_value_extractor(extractor)


def _validate_value_extractor(extractor: object, *, projection: bool = False) -> None:
    usage = "projection" if projection else "view"
    parts: tuple[object, ...] = tuple(extractor.extractors) if type(extractor) is ChainedExtractor else (extractor,)
    if not parts:
        raise ValueError(f"Unsupported {usage} extractor: empty chain")
    for item in parts:
        if type(item) is IdentityExtractor:
            continue
        if type(item) is UniversalExtractor and not item.params and isinstance(item.name, str):
            name = item.name.removesuffix("()") if projection else item.name
            if projection and (")" in name or item.params is not None and type(item.params) is not list):
                raise ValueError("Invalid projection method")
            if name.strip() and "(" not in name:
                continue
        raise ValueError(f"Unsupported {usage} extractor: {type(item).__name__}")


def _validate_predicate(node: f.Filter, memo: dict[int, object] | None = None, ancestors: tuple[int, ...] = ()) -> None:
    """Validate a view or projection predicate. Views also need a stable private copy."""
    if id(node) in ancestors:
        raise ValueError("Cyclic view predicate")
    if type(node) in (f.AlwaysFilter, f.NeverFilter, f.PresentFilter):
        return
    if type(node) is f.NotFilter:
        _validate_predicate(node.filter, memo, ancestors + (id(node),))
    elif isinstance(node, f.ArrayFilter) and type(node) in (
        f.AllFilter,
        f.AnyFilter,
        f.AndFilter,
        f.OrFilter,
        f.XorFilter,
        f.BetweenFilter,
    ):
        for part in node.filters:
            _validate_predicate(part, memo, ancestors + (id(node),))
    elif isinstance(node, f.ComparisonFilter) and type(node) in (
        f.EqualsFilter,
        f.NotEqualsFilter,
        f.IsNoneFilter,
        f.IsNotNoneFilter,
        f.InFilter,
        f.LikeFilter,
        f.RegexFilter,
        f.ContainsFilter,
        f.ContainsAnyFilter,
        f.ContainsAllFilter,
        f.LessFilter,
        f.LessEqualsFilter,
        f.GreaterFilter,
        f.GreaterEqualsFilter,
    ):
        _validate_extractor(node.extractor)
        if (
            memo is not None
            and type(node) in (f.InFilter, f.ContainsAllFilter, f.ContainsAnyFilter)
            and isinstance(node.value, set)
        ):
            # Copying a set again can reorder its JSON array between scan and subscription.
            memo[id(node.value)] = deepcopy(list(node.value))
    else:
        raise ValueError(f"Unsupported view predicate: {type(node).__name__}")


def _key_only(node: f.Filter) -> bool:
    """Narrow an already validated view predicate to tests independent of entry state."""
    if type(node) in (f.AlwaysFilter, f.NeverFilter):
        return True
    if type(node) is f.NotFilter:
        return _key_only(node.filter)
    if isinstance(node, f.ArrayFilter):
        return all(_key_only(child) for child in node.filters)
    if isinstance(node, f.ComparisonFilter):
        extractor = node.extractor
        return type(extractor) is KeyExtractor or (type(extractor) is PofExtractor and extractor.target == "key")
    return False


class ViewCapacityError(BufferError):
    """A view, local subscription or local index exceeded its capacity."""


# Complete entries retain their decoded values. Projected rows retain only a
# validated frame. A null projection and a key-only row both occupy just a key.
_ViewRow = MapEntry[K, V] | bytes | None


def _value_frame(row: _ViewRow[K, V]) -> bytes | None:
    return row._value_bytes if isinstance(row, MapEntry) else row


def _row_size(identity: bytes, row: _ViewRow[K, V]) -> int:
    return len(identity) + len(_value_frame(row) or b"")


class RepairQuery(Generic[K, V]):
    """Read an entire view or the matches among dirty keys using the same server predicate.

    The owner applies the completed result only if its view generation is still current.
    An omitted key is absent from the view, whether it expired, was deleted or left the predicate.
    """

    def __init__(
        self,
        cache: NamedMap[K, V],
        predicate: f.Filter,
        *,
        max_entries: int = 10_000,
        max_dirty_keys: int = 1_000,
        max_bytes: int = 64 * 1024 * 1024,
        reserve_pending: Callable[[int], None] | None = None,
        keys_only: bool = False,
        project: Callable[[V | None], object] | None = None,
        extractor: ValueExtractor[V, Any] | None = None,
    ) -> None:
        if max_entries < 1 or max_dirty_keys < 1:
            raise ValueError("View capacity must be positive")
        self._cache = cache
        self._keys_only = keys_only
        self._project = project
        self._serializer: Serializer = cache.session._serializer
        self._max_entries = max_entries
        self._max_bytes = max_bytes
        self._reserve_pending = reserve_pending
        self._max_dirty_keys = max_dirty_keys
        memo: dict[int, object] = {}
        _validate_predicate(predicate, memo)
        self._predicate = deepcopy(predicate, memo)
        self._encoded = self._serializer.serialize_control(self._predicate, query=True)
        self._processor: ExtractorProcessor[Any] | None = None
        if extractor is not None:
            _validate_value_extractor(extractor)
            self._processor = ExtractorProcessor(deepcopy(extractor))
            self._processor_bytes = self._serializer.serialize_control(self._processor)

    @property
    def remove_filter(self) -> f.MapEventFilter[K, V]:
        """Subscribe first, lite."""
        return f.MapEventFilter(_REMOVE, deepcopy(self._predicate))

    @property
    def upsert_filter(self) -> f.MapEventFilter[K, V] | f._EncodedEventFilter:
        """Membership-only listeners can ignore updates that stay within the predicate."""
        if self._processor is not None:
            projection = f._EventProjection(self._predicate, self._processor.extractor, _UPSERT)
            return f._EncodedEventFilter(self._serializer.serialize_control(projection))
        return f.MapEventFilter(_ENTER if self._keys_only else _UPSERT, deepcopy(self._predicate))

    def source_predicate(self, extra: f.Filter | None = None) -> f.Filter:
        if self._serializer.serialize_control(self._predicate, query=True) != self._encoded:
            raise ValueError("View predicate encoding changed")
        if extra is None:
            return self._predicate
        memo: dict[int, object] = {}
        _validate_predicate(extra, memo)
        return self._predicate.And(deepcopy(extra, memo))

    def write_guard(self) -> f.Filter:
        if not _key_only(self._predicate):
            raise ValueError("A writable view requires a key-only predicate")
        return self.source_predicate()

    def _identity(self, key: K) -> bytes:
        if key is None:
            raise ValueError("Missing view key")
        return self._serializer.serialize_key(key)

    def _checked_identity(self, key: K, wire: bytes | None) -> bytes:
        frame = self._identity(key)
        # A server JSON string can spell the same code point as UTF-8 or a surrogate pair.
        json_string = self._serializer.format == "json" and type(key) is str
        if not wire or (wire != frame and not json_string):
            raise ValueError("Incomplete entry or non-reproducible view key")
        return frame

    def event_key(self, wire: bytes) -> tuple[K, bytes]:
        """Keep a private key for repair, independent of mutable public event objects."""
        key = self._serializer.deserialize_key(wire)
        return key, self._checked_identity(key, wire)

    def _restrictable(self, key: object) -> bool:
        if self._serializer.format == "pof":
            # InKeySetFilter uses the same boxed roots and registered writers as
            # serialize_key. A data-only UserType cannot be nested in a control.
            return not isinstance(key, _pof.UserType)
        # JSON has no boxed-width information inside the collection.
        return type(key) in (str, bool) or (type(key) is int and -(2**31) <= key < 2**31)

    def batches(self, keys: Iterable[K]) -> Iterable[tuple[K, ...]]:
        """Limit restricted requests to 256 keys. An unsupported key needs only one full rescan."""
        pending = tuple(keys)
        if any(not self._restrictable(key) for key in pending):
            yield pending
        else:
            for start in range(0, len(pending), 256):
                yield pending[start : start + 256]

    async def source_keys(self, keys: Iterable[K]) -> dict[bytes, K]:
        # Take ownership before advancing a potentially mutable input iterator.
        result: dict[bytes, K] = {}
        remaining = self._max_bytes
        for n, key in enumerate(keys, 1):
            (frame,) = self._serializer._read_keys((key,))
            if frame not in result:
                remaining -= len(frame)
                if remaining < 0 or len(result) >= self._max_entries:
                    raise ViewCapacityError("Source selection capacity exceeded")
                result[frame] = self.event_key(frame)[0]
            if n % 64 == 0:
                await asyncio.sleep(0)
        return result

    async def source_scope(self, keys: Iterable[K] | None, extra: f.Filter | None) -> f.Filter:
        if keys is not None and extra is not None:
            raise ValueError("Specify keys or a filter, not both")
        if keys is None:
            return self.source_predicate(extra)
        selected = await self.source_keys(keys)
        if not all(self._restrictable(k) for k in selected.values()):
            raise ValueError("Cannot restrict source aggregation to these keys")
        predicate = self.source_predicate()
        scope = f.Filters.for_keys(predicate, selected.values()) if selected else f.Filters.never()
        return f._ViewKeys(scope, tuple(selected))

    async def source_entries(self, keys: Iterable[K] | None, extra: f.Filter | None) -> tuple[MapEntry[K, V], ...]:
        # Reuse the ordinary entry reader with independent budgets. Never call
        # the projection or charge anything to a pending repair.
        remaining = self._max_bytes

        def reserve(size: int) -> None:
            nonlocal remaining
            remaining -= size
            if remaining < 0:
                raise ViewCapacityError("Source result byte limit exceeded")

        query = RepairQuery(
            self._cache,
            self.source_predicate(extra),
            max_entries=self._max_entries,
            max_bytes=self._max_bytes,
            max_dirty_keys=self._max_entries,
            reserve_pending=reserve,
        )
        order: Iterable[bytes]
        if keys is None:
            rows = await query.read()
            order = rows.keys()
        else:
            requested = await self.source_keys(keys)
            rows = {}
            for batch in self.batches(requested.values()):
                rows.update(await query.read(batch))
            order = requested.keys()
        # A wildcard scan can also encounter a non-finite JSON number or
        # an invalid Unicode scalar that a permissive decoder round-trips.
        for frame in rows:
            self._serializer._key_identity(frame)
        return tuple(cast(MapEntry[K, V], rows[key]) for key in order if key in rows)

    async def _stage(self, entry: MapEntry[K, V] | None) -> _ViewRow[K, V]:
        if self._processor is not None and entry is not None:
            return self.projection_frame(entry.value)
        if self._project is None or entry is None:
            return entry
        result = self._project(entry.value)
        if isawaitable(result):
            result = await result
        return self.projection_frame(result)

    def projection_frame(self, result: object) -> bytes | None:
        # Index lookup must use the same encoding and validation as publication.
        if result is None:
            return None
        frame = self._serializer.serialize(result)
        decoded: object = self._serializer.deserialize(frame)
        if type(decoded) is not type(result):
            raise TypeError("Projected value changed type during serialization")
        return frame

    async def _companion_keys(self, predicate: f.Filter) -> set[bytes]:
        # Some v0 proxies report a successful EOF after a failed InvokeAll.
        # Bound even a full-scan fallback and compare before publishing any rows.
        expected: set[bytes] = set()
        remaining = self._max_bytes
        async with aclosing(await self._cache._view_key_frames(predicate)) as keys:
            async for wire in keys:
                _, identity = self.event_key(wire)
                if identity in expected:
                    raise ValueError("Duplicate extraction key")
                remaining -= len(identity)
                if len(expected) >= self._max_entries or remaining < 0:
                    raise ViewCapacityError("Extraction key capacity exceeded")
                expected.add(identity)
                if len(expected) % 64 == 0:
                    await asyncio.sleep(0)
        return expected

    async def read(self, keys: Iterable[K] | None = None) -> dict[bytes, _ViewRow[K, V]]:
        """Stage matches by serialized key. None requests a full scan, an empty batch does no I/O."""
        from . import _TIMEOUT_CONTEXT_VAR

        timeout = _TIMEOUT_CONTEXT_VAR.get(self._cache.session.options.request_timeout_seconds)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        async with asyncio.timeout_at(deadline):
            predicate = self.source_predicate()
            requested: dict[bytes, K] | None = None
            restricted = False
            if keys is not None:
                requested = {}
                for index, key in enumerate(keys, 1):
                    if index % 64 == 0:
                        await asyncio.sleep(0)
                    requested[self._identity(key)] = key
                    if len(requested) > self._max_dirty_keys:
                        raise BufferError("Dirty key limit exceeded")
                if not requested:
                    return {}
                if all(self._restrictable(k) for k in requested.values()):
                    predicate = f.Filters.for_keys(predicate, requested.values())
                    restricted = True

            if loop.time() >= deadline:
                raise TimeoutError
            expected = None
            stream: AsyncIterator[bytes | MapEntry[K, V]]
            if self._processor is not None:
                if self._serializer.serialize_control(self._processor) != self._processor_bytes:
                    raise ValueError("View extractor encoding changed")
                if (
                    getattr(self._cache.session, "transport", None) is not Transport.EXTEND
                    and self._cache.session._protocol_version == 0
                ):
                    expected = await self._companion_keys(predicate)
                    if loop.time() >= deadline:
                        raise TimeoutError
                stream = await self._cache._view_extract(self._processor, predicate)
            elif self._keys_only:
                stream = await self._cache._view_key_frames(predicate)
            else:
                stream = await self._cache._view_entries(filter=predicate)
            matches: dict[bytes, _ViewRow[K, V]] = {}
            try:
                count = 0
                resident = 0
                async for row in stream:
                    count += 1
                    if count % 64 == 0:
                        # Buffered results may never suspend. Give cancellation a chance even during a rescan.
                        await asyncio.sleep(0)
                    if isinstance(row, bytes):
                        # The frame itself is the membership record. Never load a source value.
                        _, frame = self.event_key(row)
                        entry = None
                    else:
                        entry = row
                        frame = self._checked_identity(entry.key, entry._key_bytes)
                    if expected is not None:
                        if frame not in expected:
                            raise ValueError("Unexpected or duplicate extraction row")
                        expected.remove(frame)
                    if requested is not None and frame not in requested:
                        if restricted:
                            raise ValueError("Unexpected key in restricted query")
                        continue  # Full scan fallback, keep only this dirty batch.
                    if frame in matches:
                        raise ValueError("Duplicate view key")
                    if len(matches) >= self._max_entries:
                        raise ViewCapacityError("View entry limit exceeded")
                    staged = await self._stage(entry)
                    size = _row_size(frame, staged)
                    if requested is None:
                        resident += size
                        if resident > self._max_bytes:
                            raise ViewCapacityError("View byte limit exceeded")
                    elif self._reserve_pending is not None:
                        self._reserve_pending(size)
                    matches[frame] = staged
            finally:
                close = getattr(stream, "aclose", None)
                if close is not None:
                    await close()
            if loop.time() >= deadline:
                raise TimeoutError
            if expected:
                raise ValueError("Incomplete server extraction")
            return matches
