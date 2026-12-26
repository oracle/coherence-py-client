# Copyright (c) 2026, Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Outbound server controls from coherence-pof-config.xml. Never bind these IDs to application classes."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Sequence

from . import _pof as wire
from . import filter as f
from .aggregator import CountAggregator, EntryAggregator
from .comparator import Comparator, ExtractorComparator, InverseComparator, SafeComparator
from .extractor import ChainedExtractor, IdentityExtractor, UniversalExtractor, ValueExtractor
from .pof import PofContext, _ObjectWriter
from .processor import EntryProcessor, ExtractorProcessor
from .serialization import PofSerializer

_CONTROLS = (f.Filter, ValueExtractor, Comparator, EntryAggregator, EntryProcessor)
_EMPTY = {IdentityExtractor: 52, f.AlwaysFilter: 61, f.NeverFilter: 80, f.PresentFilter: 84, CountAggregator: 28}
_COMPARISONS: dict[type[Any], int] = {
    f.EqualsFilter: 68,
    f.GreaterEqualsFilter: 69,
    f.GreaterFilter: 70,
    f.InFilter: 71,
    f.IsNotNoneFilter: 73,
    f.IsNoneFilter: 74,
    f.LessEqualsFilter: 75,
    f.LessFilter: 76,
    f.NotEqualsFilter: 81,
}
_COMPOSITES: dict[type[Any], int] = {
    f.AllFilter: 60,
    f.AndFilter: 62,
    f.AnyFilter: 63,
    f.BetweenFilter: 64,
    f.OrFilter: 83,
    f.XorFilter: 86,
}


@dataclass(frozen=True)
class _ObjectArray:
    values: Sequence[object]


@dataclass(frozen=True)
class _Set:
    values: list[object]
    keys: bool = False


def _record(type_id: int, *fields: object) -> wire.UserType:
    return wire.UserType(type_id, 0, tuple(enumerate(fields)))


def _control(value: Any, query: bool) -> wire.UserType:
    # Match exact builders. An unsupported subclass can carry additional state.
    cls = type(value)
    if cls in _EMPTY:
        return _record(_EMPTY[cls])
    if cls in _COMPARISONS:
        # writeObject keeps boxed types, including small integers, false and null.
        operand = _Set(list(value.value)) if cls is f.InFilter else value.value
        return _record(_COMPARISONS[cls], value.extractor, operand)
    if cls in _COMPOSITES:
        return _record(_COMPOSITES[cls], _ObjectArray(value.filters))
    if cls is f.NotFilter:
        return _record(82, value.filter)
    if cls is f.InKeySetFilter:
        if not query:
            raise ValueError("InKeySetFilter is query-only")
        return _record(72, value.filter, _Set(value.keys, keys=True))
    if cls is f.MapEventFilter:
        if type(value.mask) is not int or not 0 < value.mask <= 0x3F:
            raise ValueError("Invalid MapEventFilter mask")
        # The first property retains its explicit type even for a small mask.
        return _record(79, wire.Int32(value.mask), value.filter)
    if cls is UniversalExtractor:
        if value.params:
            raise wire.UnsupportedType("Unsupported POF UniversalExtractor with parameters")
        return _record(192, value.name)
    if cls is ChainedExtractor:
        return _record(50, _ObjectArray(value.extractors))
    if cls is ExtractorProcessor:
        return _record(95, value.extractor)
    if cls is ExtractorComparator:
        return _record(44, value.extractor)
    if cls is InverseComparator:
        return _record(42, value.comparator, wire.Compact(True))
    if cls is SafeComparator:
        if not value.nullFirst:
            return _record(43, value.comparator)
        return _record(43, value.comparator, wire.Compact(True))
    raise wire.UnsupportedType(f"No POF control mapping for {cls.__name__}")


class _ControlWriter(_ObjectWriter):
    def __init__(self, context: PofContext, query: bool):
        super().__init__(context)
        self.query = query

    def write(self, value: object, depth: int = 0) -> None:
        if isinstance(value, _CONTROLS):
            # Only records constructed by the mappings above may use reserved IDs.
            wire._Writer.write(self, _control(value, self.query and depth == 0), depth)
        elif isinstance(value, _ObjectArray):
            self.consume(depth)
            self.packed(-24)  # T_ARRAY, distinct from T_COLLECTION
            self.packed(len(value.values))
            for item in value.values:
                self.write(item, depth + 1)
        elif isinstance(value, _Set):
            self.consume(depth)
            self.packed(wire._COLLECTION)
            self.packed(len(value.values))
            # Equivalent IN predicates must coalesce even when set iteration
            # order differs. Encode each operand once within the shared budget.
            start = len(self.data)
            frames = []
            for item in value.values:
                if value.keys:
                    PofSerializer._check_key(item)
                offset = len(self.data)
                super().write(item, depth + 1)
                frames.append(bytes(self.data[offset:]))
            if value.keys:
                if len(set(frames)) != len(frames):
                    raise wire.PofError("Multiple cache keys have the same POF encoding")
            else:
                self.data[start:] = b"".join(sorted(frames))
        else:
            super().write(value, depth)


def encode_control(value: object, context: PofContext | None, *, query: bool) -> bytes:
    if not isinstance(value, _CONTROLS):
        raise wire.UnsupportedType(f"No POF control mapping for {type(value).__name__}")
    writer = _ControlWriter(context or PofContext(), query)
    writer.write(value)
    return wire._MARKER + bytes(writer.data)
