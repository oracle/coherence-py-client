# Copyright (c) 2026, Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Outbound server controls from coherence-pof-config.xml. Never bind these IDs to application classes."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Sequence

from . import _pof as wire
from . import aggregator as a
from . import filter as f
from .aggregator import CountAggregator, EntryAggregator
from .comparator import Comparator, ExtractorComparator, InverseComparator, SafeComparator
from .extractor import ChainedExtractor, IdentityExtractor, MultiExtractor, UniversalExtractor, ValueExtractor
from .pof import PofContext, _ObjectReader, _ObjectWriter
from .processor import EntryProcessor, ExtractorProcessor
from .serialization import PofSerializer

_CONTROLS = (f.Filter, ValueExtractor, Comparator, EntryAggregator, EntryProcessor)
_EMPTY = {IdentityExtractor: 52, f.AlwaysFilter: 61, f.NeverFilter: 80, f.PresentFilter: 84, CountAggregator: 28}
_COMPARISONS: dict[type[Any], int] = {
    f.ContainsAllFilter: 65,
    f.ContainsAnyFilter: 66,
    f.ContainsFilter: 67,
    f.EqualsFilter: 68,
    f.GreaterEqualsFilter: 69,
    f.GreaterFilter: 70,
    f.InFilter: 71,
    f.IsNotNoneFilter: 73,
    f.IsNoneFilter: 74,
    f.LessEqualsFilter: 75,
    f.LessFilter: 76,
    f.NotEqualsFilter: 81,
    f.RegexFilter: 201,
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
class _Char:
    code: int


@dataclass(frozen=True)
class _ObjectArray:
    values: Sequence[object]


@dataclass(frozen=True)
class _Set:
    values: list[object]
    keys: bool = False


def _record(type_id: int, *fields: object) -> wire.UserType:
    return wire.UserType(type_id, 0, tuple(enumerate(fields)))


_EXTRACTING_AGGREGATORS = {
    a.AverageAggregator: 20,
    a.SumAggregator: 23,
    a.DistinctValuesAggregator: 29,
    a.ReducerAggregator: 250,
}


def _timeout(value: int) -> object:
    if type(value) not in (int, a.Timeout) or not -1 <= value < 2**63:
        raise wire.UnsupportedType("Invalid POF priority timeout")
    return wire.Compact(wire.Int32(int(value))) if value <= 22 else wire.Int64(int(value))


def _aggregate(value: Any) -> wire.UserType:
    cls = type(value)
    if cls in (*_EXTRACTING_AGGREGATORS, a.MaxAggregator, a.MinAggregator, a.GroupAggregator, a.TopAggregator):
        if not isinstance(getattr(value, "extractor", None), ValueExtractor):
            raise wire.UnsupportedType(f"Invalid POF extractor for {cls.__name__}")
    # AbstractAggregator writes a primitive parallel flag, then the extractor.
    if cls in _EXTRACTING_AGGREGATORS:
        return _record(_EXTRACTING_AGGREGATORS[cls], False, value.extractor)
    if cls in (a.MaxAggregator, a.MinAggregator):
        return _record(24 if cls is a.MaxAggregator else 25, False, value.extractor, None)
    if cls is a.TopAggregator:
        n = value.results
        if type(n) is not int or not 1 <= n < 2**31:
            raise wire.UnsupportedType("Expected a positive POF top count")
        if value.comparator is not None and not isinstance(value.comparator, Comparator):
            raise wire.UnsupportedType("Expected a POF top comparator")
        size = wire.Int32(n)
        return _record(
            252,
            False,
            value.extractor,
            value.comparator if value.comparator is not None else SafeComparator(),
            wire.Compact(size) if n <= 22 else size,
        )
    if cls is a.CompositeAggregator:
        if not value.aggregators or not all(isinstance(item, EntryAggregator) for item in value.aggregators):
            raise wire.UnsupportedType("Invalid POF composite aggregator")
        return _record(26, _ObjectArray(value.aggregators))
    if cls is a.GroupAggregator and isinstance(value.aggregator, EntryAggregator):
        if isinstance(value.extractor, MultiExtractor):
            raise wire.UnsupportedType("POF group keys must be hashable, not multi-extractor lists")
        if value.filter is not None and not isinstance(value.filter, f.Filter):
            raise wire.UnsupportedType("Invalid POF group filter")
        return _record(34, value.extractor, value.aggregator, value.filter)
    if cls is a.PriorityAggregator and isinstance(value.aggregator, EntryAggregator):
        if type(value.scheduling_priority) is not a.Schedule:
            raise wire.UnsupportedType("Invalid POF scheduling priority")
        fields: list[tuple[int, object]] = [(0, wire.Int32(value.scheduling_priority.value))]
        for index, timeout in enumerate((value.execution_timeout_in_millis, value.request_timeout_in_millis), 1):
            encoded = _timeout(timeout)
            if timeout:
                fields.append((index, encoded))
        fields.append((10, value.aggregator))
        return wire.UserType(39, 0, tuple(fields))
    raise wire.UnsupportedType(f"No POF control mapping for {cls.__name__}")


def _control(value: Any, query: bool) -> wire.UserType:
    # Match exact builders. An unsupported subclass can carry additional state.
    cls = type(value)
    if cls in _EMPTY:
        return _record(_EMPTY[cls])
    if isinstance(value, EntryAggregator):
        return _aggregate(value)
    if cls in (f.LikeFilter, f.RegexFilter) and type(value.value) is not str:
        raise wire.UnsupportedType(f"{cls.__name__} requires a string pattern")
    if cls is f.LikeFilter:
        escape = value.escapeChar
        if type(escape) is not str or len(escape) != 1 or ord(escape) > 0xFFFF or 0xD800 <= ord(escape) <= 0xDFFF:
            raise wire.UnsupportedType("LikeFilter escape must be one non-surrogate Java char")
        if type(value.ignoreCase) is not bool:
            raise wire.UnsupportedType("LikeFilter ignore_case must be a bool")
        fields: list[tuple[int, object]] = [(0, value.extractor), (1, value.value)]
        if value.ignoreCase:
            fields.append((2, wire.Compact(True)))
        if ord(escape):
            fields.append((3, _Char(ord(escape))))
        return wire.UserType(77, 0, tuple(fields))
    if cls in _COMPARISONS:
        # writeObject keeps boxed types, including small integers, false and null.
        operand = value.value
        if cls in (f.InFilter, f.ContainsAllFilter, f.ContainsAnyFilter):
            if not isinstance(operand, (set, frozenset, list, tuple)):
                raise wire.UnsupportedType(f"{cls.__name__} requires a collection of operands")
            operand = _Set(list(operand))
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
        if not isinstance(value.name, str) or not value.name.strip():
            raise wire.UnsupportedType("UniversalExtractor requires a nonempty property or method name")
        return _record(192, value.name)
    if cls in (ChainedExtractor, MultiExtractor):
        if not value.extractors or not all(isinstance(e, ValueExtractor) for e in value.extractors):
            raise wire.UnsupportedType(f"{cls.__name__} requires one or more extractors")
        return _record(50 if cls is ChainedExtractor else 54, _ObjectArray(value.extractors))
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
        elif isinstance(value, _Char):
            self.consume(depth)
            if value.code <= 22 or value.code == 0xFFFF:
                self.compact(wire.Int32(-1 if value.code == 0xFFFF else value.code))
            else:
                self.packed(-14)  # T_CHAR, one UTF-8 character without a length
                self.append(chr(value.code).encode("utf-8"))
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


class ResultReader(_ObjectReader):
    """Additional result shapes, scoped to server operations, never cache values."""

    def read_value(self, tag: int, depth: int) -> object:
        if tag == -24:  # T_ARRAY (TopNAggregator)
            return [self.read(depth + 1) for _ in range(self.count())]
        if tag in (-8, -9, -10):  # T_DECIMAL32, T_DECIMAL64, T_DECIMAL128
            precision, maximum = {-8: (7, 96), -9: (16, 384), -10: (34, 6144)}[tag]
            unscaled = self.packed(128)
            scale = self.packed()
            if abs(unscaled) >= 10**precision or not 1 - maximum <= scale <= maximum:
                raise wire.PofError("Invalid POF decimal precision or scale")
            # Construct directly so the caller's decimal context never rounds the result.
            return Decimal((int(unscaled < 0), tuple(map(int, str(abs(unscaled)))), -scale))
        return super().read_value(tag, depth)

    def read_record(self, type_id: int, version: int, depth: int) -> object:
        if type_id in (11, 17):  # NullImplementation.getSet() and getMap()
            if version or self.packed() != -1:
                raise wire.PofError("Invalid POF empty result")
            return [] if type_id == 11 else {}
        return super().read_record(type_id, version, depth)
