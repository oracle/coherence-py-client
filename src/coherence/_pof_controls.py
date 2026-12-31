# Copyright (c) 2026, Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Outbound server controls from coherence-pof-config.xml. Never bind these IDs to application classes."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Sequence

from . import _pof as wire
from . import _pof_ai
from . import aggregator as a
from . import ai
from . import filter as f
from . import processor as p
from .aggregator import CountAggregator, EntryAggregator
from .comparator import (
    ChainedComparator,
    Comparator,
    ExtractorComparator,
    InverseComparator,
    SafeComparator,
    _validate_value_comparator,
)
from .extractor import (
    _POF_RESULT_TYPES,
    ChainedExtractor,
    ComparisonValueExtractor,
    CompositeUpdater,
    ConditionalExtractor,
    IdentityExtractor,
    KeyExtractor,
    MultiExtractor,
    PofExtractor,
    PofUpdater,
    UniversalExtractor,
    UniversalUpdater,
    ValueExtractor,
    _require_materialized,
    _SimplePofPath,
)
from .pof import PofContext, _ObjectReader, _ObjectWriter
from .processor import EntryProcessor, ExtractorProcessor
from .serialization import PofSerializer

_CONTROLS = (
    f.Filter,
    ValueExtractor,
    _SimplePofPath,
    PofUpdater,
    Comparator,
    EntryAggregator,
    EntryProcessor,
    ai.BinaryQuantIndex,
)
_EMPTY: dict[type[Any], int] = {
    IdentityExtractor: 52,
    f.AlwaysFilter: 61,
    f.NeverFilter: 80,
    f.PresentFilter: 84,
    CountAggregator: 28,
}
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


_EXTRACTING_AGGREGATORS: dict[type[Any], int] = {
    a.AverageAggregator: 20,
    a.DecimalMaxAggregator: 21,
    a.DecimalMinAggregator: 22,
    a.SumAggregator: 23,
    a.DistinctValuesAggregator: 29,
    a.LongSumAggregator: 38,
    a.LongMinAggregator: 37,
    a.LongMaxAggregator: 36,
    a.DoubleSumAggregator: 33,
    a.DoubleAverageAggregator: 30,
    a.DoubleMinAggregator: 32,
    a.DoubleMaxAggregator: 31,
    a.ReducerAggregator: 250,
}


def _timeout(value: int) -> object:
    if type(value) not in (int, a.Timeout) or not -1 <= value < 2**63:
        raise wire.UnsupportedType("Invalid POF priority timeout")
    return wire.Compact(wire.Int32(int(value))) if value <= 22 else wire.Int64(int(value))


def _priority(type_id: int, delegate: object, priority: int, execution: int, request: int) -> wire.UserType:
    if type(priority) is not int or priority not in (0, 1, 2):
        raise wire.UnsupportedType("Invalid POF scheduling priority")
    fields: list[tuple[int, object]] = [(0, wire.Int32(priority))]
    for index, timeout in enumerate((execution, request), 1):
        encoded = _timeout(timeout)
        if timeout:
            fields.append((index, encoded))
    fields.append((10, delegate))
    return wire.UserType(type_id, 0, tuple(fields))


def _aggregate(value: Any) -> wire.UserType:
    cls = type(value)
    if cls in (*_EXTRACTING_AGGREGATORS, a.MaxAggregator, a.MinAggregator, a.GroupAggregator, a.TopAggregator):
        if not isinstance(getattr(value, "extractor", None), ValueExtractor):
            raise wire.UnsupportedType(f"Invalid POF extractor for {cls.__name__}")
    # AbstractAggregator writes a primitive parallel flag, then the extractor.
    if cls in _EXTRACTING_AGGREGATORS:
        return _record(_EXTRACTING_AGGREGATORS[cls], False, value.extractor)
    if cls in (a.MaxAggregator, a.MinAggregator):
        if value.comparator is not None:
            _validate_value_comparator(value.comparator)
        return _record(24 if cls is a.MaxAggregator else 25, False, value.extractor, value.comparator)
    if cls is a.TopAggregator:
        n = value.results
        if type(n) is not int or not 1 <= n < 2**31:
            raise wire.UnsupportedType("Expected a positive POF top count")
        if value.comparator is not None and not isinstance(value.comparator, Comparator):
            raise wire.UnsupportedType("Expected a POF top comparator")
        if value.comparator is not None:
            _validate_value_comparator(value.comparator)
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
            a._validate_group_label(value.extractor)
        if value.filter is not None and not isinstance(value.filter, f.Filter):
            raise wire.UnsupportedType("Invalid POF group filter")
        return _record(34, value.extractor, value.aggregator, value.filter)
    if cls is a.PriorityAggregator and isinstance(value.aggregator, EntryAggregator):
        if type(value.scheduling_priority) is not a.Schedule:
            raise wire.UnsupportedType("Invalid POF scheduling priority")
        return _priority(
            39,
            value.aggregator,
            value.scheduling_priority.value,
            value.execution_timeout_in_millis,
            value.request_timeout_in_millis,
        )
    raise wire.UnsupportedType(f"No POF control mapping for {cls.__name__}")


@dataclass(frozen=True)
class _Operand:
    value: object
    versionable: bool = False
    key: bool = False


@dataclass(frozen=True)
class _Entries:
    entries: dict[object, object]
    versionable: bool = False


def _flag(value: object) -> bool:
    if type(value) is not bool:
        raise wire.UnsupportedType("Expected a boolean control option")
    return value


def _with_flags(type_id: int, fields: list[object], *flags: bool) -> wire.UserType:
    # Java writeBoolean omits false and uses the compact true constant after property zero.
    items = list(enumerate(fields))
    items.extend((i, wire.Compact(True)) for i, flag in enumerate(flags, len(fields)) if _flag(flag))
    return wire.UserType(type_id, 0, tuple(items))


def _processor(value: Any) -> wire.UserType:
    cls = type(value)
    if cls is p.NullProcessor:
        return _record(16)
    if cls is p.PreloadRequest:
        return _record(98)
    if cls is p.TouchProcessor:
        return _record(105)
    if cls is p.CompositeProcessor:
        if not value.processors or not all(isinstance(child, EntryProcessor) for child in value.processors):
            raise wire.UnsupportedType("Expected a nonempty processor sequence")
        return _record(90, _ObjectArray(value.processors))
    if cls in (p.ConditionalProcessor, p.ConditionalPut, p.ConditionalPutAll, p.ConditionalRemove):
        if not isinstance(value.filter, f.Filter) or isinstance(value.filter, f.MapEventFilter):
            raise wire.UnsupportedType("Expected a processor predicate")
        if cls is p.ConditionalPut:
            return _with_flags(92, [value.filter, _Operand(value.value)], value.return_)
        if cls is p.ConditionalPutAll:
            return _record(93, value.filter, _Entries(value.entries))
        if cls is p.ConditionalRemove:
            # Unlike ConditionalPut, ConditionalRemove writes a boxed Boolean.
            return _record(94, value.filter, _flag(value.return_value))
        if isinstance(value.processor, EntryProcessor):
            return _record(91, value.filter, value.processor)
    if cls is p.VersionedPut:
        return _with_flags(101, [_Operand(value.value, True)], value.allowInsert, value.return_current)
    if cls is p.VersionedPutAll:
        return _with_flags(102, [_Entries(value.entries, True)], value.allowInsert, value.return_current)
    if cls is p.UpdaterProcessor:
        if type(value.updater) not in (UniversalUpdater, CompositeUpdater, PofUpdater):
            raise wire.UnsupportedType("Unsupported POF updater")
        return _record(100, value.updater, _Operand(value.value))
    if cls in (p.NumberIncrementor, p.NumberMultiplier):
        if value.manipulator is not None and type(value.manipulator) not in (CompositeUpdater, p.PropertyManipulator):
            raise wire.UnsupportedType("Unsupported POF manipulator")
        increment = cls is p.NumberIncrementor
        number = value.increment if increment else value.multiplier
        if type(number) not in (wire.Int16, wire.Int32, wire.Int64, wire.Float32, wire.Float64):
            raise wire.UnsupportedType("Expected a boxed POF numeric operand")
        return _with_flags(
            96 if increment else 97,
            [value.manipulator, number],
            value.postInc if increment else value.postMultiplication,
        )
    raise wire.UnsupportedType(f"No POF control mapping for {cls.__name__}")


def _manipulator(value: Any) -> wire.UserType:
    if type(value) is CompositeUpdater:
        if isinstance(value.extractor, ValueExtractor) and type(value.updater) in (UniversalUpdater, CompositeUpdater):
            # Leave both children to the same depth and value budget as the enclosing processor.
            return _record(51, value.extractor, value.updater)
    if type(value) is UniversalUpdater:
        if isinstance(value.name, str) and value.name and "(" not in value.name:
            return _record(193, value.name)
    if type(value) is p.PropertyManipulator:
        if p._valid_bean_path(value.property_name):
            return _with_flags(99, [value.property_name], value.useIsPrefix)
    raise wire.UnsupportedType(f"Unsupported POF manipulator {type(value).__name__}")


class _SemiLiteEventTransformer:
    pass


def _partition_set(parts: f._PartitionSet) -> wire.UserType:
    # Even a small count has an explicit Integer tag at property zero.
    size = wire.Int32(parts.count)
    # PartitionSet chooses the representation by cardinality. A sparse set
    # stores gaps from zero, a dense set stores signed 64-bit words.
    ids = parts.ids
    if not ids:
        return _record(171, size)
    if len(ids) == parts.count:
        return _record(171, size, wire.Compact(wire.Int32(3)))
    if len(ids) < parts.count >> 5:
        gaps = tuple(current - previous for current, previous in zip(ids, (0, *ids[:-1]), strict=True))
        return _record(171, size, wire.Compact(wire.Int32(1)), wire.Int32Array(gaps))
    return wire.UserType(171, 0, ((0, size), (1, wire.Compact(wire.Int32(2))), (3, wire.Int64Array(parts.words))))


def _control(value: Any, query: bool) -> wire.UserType:
    # Match exact builders. An unsupported subclass can carry additional state.
    cls = type(value)
    if cls in (ai.SimilaritySearch, ai.BinaryQuantIndex):
        return _pof_ai.control(value)
    if cls in _EMPTY:
        return _record(_EMPTY[cls])
    if isinstance(value, EntryAggregator):
        return _aggregate(value)
    if cls in (*_COMPARISONS, f.LikeFilter) and not isinstance(value.extractor, ValueExtractor):
        raise wire.UnsupportedType("Expected a comparison extractor")
    if cls in (f.LikeFilter, f.RegexFilter) and type(value.value) is not str:
        raise wire.UnsupportedType(f"{cls.__name__} requires a string pattern")
    if cls is f.LikeFilter:
        escape = value.escapeChar
        f.LikeFilter._validate_escape(escape)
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
    if cls is f._PageFilter:
        if not query:
            raise ValueError("LimitFilter is query-only and must be outermost")
        size = wire.Int32(value.pageSize)
        # An empty nested user type leaves the next primitive explicitly tagged.
        page_fields: list[tuple[int, object]] = [
            (0, value.filter),
            (1, size if value.pageSize > 22 or type(value.filter) in _EMPTY else wire.Compact(size)),
        ]
        if value.page:
            page = wire.Int32(value.page)
            page_fields.append((2, page if value.page > 22 else wire.Compact(page)))
        page_fields.extend(((3, value.comparator), (4, None), (5, None)))
        return wire.UserType(78, 0, tuple(page_fields))
    if cls is f.PartitionedFilter:
        if not query:
            raise ValueError("PartitionedFilter is query-only and must be outermost")
        value._validate()
        return _record(202, value.filter, value.partitions)
    if cls is f.KeyAssociatedFilter:
        if not query:
            raise ValueError("KeyAssociatedFilter is query-only and must be outermost")
        value._validate()
        return _record(200, value.filter, _Operand(value.host_key, key=True))
    if cls is f.InKeySetFilter:
        if not query:
            raise ValueError("InKeySetFilter is query-only")
        return _record(72, value.filter, _Set(value.keys, keys=True))
    if cls is f.ValueChangeEventFilter:
        return _record(85, value.extractor)
    if cls is f.CacheEventFilter:
        # After an empty nested user type the next primitive has an explicit type.
        origin = wire.Int32(value.syntheticMask)
        mask = origin if type(value.filter) in _EMPTY else wire.Compact(origin)
        return wire.UserType(203, 0, ((0, wire.Int32(value.mask)), (1, value.filter), (10, mask)))
    if cls is f.SemiLiteEventFilter:
        return _record(88, f.MapEventFilter(value.mask, value.filter), _SemiLiteEventTransformer())
    if cls is ConditionalExtractor:
        if not isinstance(value.extractor, ValueExtractor) or not isinstance(value.filter, f.Filter):
            raise wire.UnsupportedType("Conditional index requires a filter and an extractor")
        return _record(190, value.filter, value.extractor, _flag(value.forwardIndex), wire.Compact(True))
    if cls in (f.PriorityFilter, p.PriorityProcessor):
        kind, delegate = (87, value.filter) if cls is f.PriorityFilter else (103, value.processor)
        return _priority(kind, delegate, value.schedulingPriority, value.executionTimeout, value.requestTimeout)

    if cls is f._EventProjection:
        return _record(88, value.filter, value.transformer)
    if cls is f.MapEventFilter:
        if type(value.mask) is not int or not 0 < value.mask <= 0x3F:
            raise ValueError("Invalid MapEventFilter mask")
        # The first property retains its explicit type even for a small mask.
        return _record(79, wire.Int32(value.mask), value.filter)
    if cls is _SimplePofPath:
        return _record(140, wire.Int32Array(value.indexes))
    if cls is PofExtractor:
        # Java stores the expected POF type as a Long offset from T_UNKNOWN (-65).
        target = wire.Int32(1 if value.target == "key" else 0)
        if value.result_type is None:
            return _record(58, target, value.navigator)
        return _record(58, target, value.navigator, wire.Int64(65 + _POF_RESULT_TYPES[value.result_type]))
    if cls is PofUpdater:
        return _record(59, value.navigator)
    if cls is ComparisonValueExtractor:
        value._validate()
        return _record(57, _ObjectArray(value.extractors), value.comparator)
    if cls is KeyExtractor:
        _require_materialized(value.extractor)
        return _record(53, value.extractor)
    if cls is UniversalExtractor:
        if value.params:
            raise wire.UnsupportedType("Unsupported POF UniversalExtractor with parameters")
        if not isinstance(value.name, str) or not value.name.strip():
            raise wire.UnsupportedType("UniversalExtractor requires a nonempty property or method name")
        return _record(192, value.name)
    if cls in (ChainedExtractor, MultiExtractor):
        if not value.extractors or not all(isinstance(e, ValueExtractor) for e in value.extractors):
            raise wire.UnsupportedType(f"{cls.__name__} requires one or more extractors")
        if cls is ChainedExtractor:
            for step in value.extractors[1:]:
                _require_materialized(step)
        return _record(50 if cls is ChainedExtractor else 54, _ObjectArray(value.extractors))
    if cls is ExtractorProcessor:
        if not isinstance(value.extractor, ValueExtractor):
            raise wire.UnsupportedType("Extraction requires a POF extractor")
        return _record(95, value.extractor)
    if isinstance(value, EntryProcessor):
        return _processor(value)
    if cls is ExtractorComparator:
        _require_materialized(value.extractor)
        return _record(44, value.extractor)
    if cls is ChainedComparator:
        if not value.comparators or not all(isinstance(c, Comparator) for c in value.comparators):
            raise wire.UnsupportedType("Expected a nonempty comparator chain")
        return _record(40, _ObjectArray(value.comparators))
    if cls in (InverseComparator, SafeComparator):
        if value.comparator is not None and not isinstance(value.comparator, Comparator):
            raise wire.UnsupportedType("Expected a comparator delegate")
        if cls is InverseComparator:
            return _record(42, value.comparator, wire.Compact(True))
        return _with_flags(43, [value.comparator], value.nullFirst)
    raise wire.UnsupportedType(f"No POF control mapping for {cls.__name__}")


class _ControlWriter(_ObjectWriter):
    def __init__(self, context: PofContext, query: bool):
        super().__init__(context)
        self.query = query
        self._operand = False
        self._event_child: object | None = None

    def _write_operand(self, value: object, depth: int, versionable: bool = False) -> None:
        if versionable:
            item = self._context._by_class.get(type(value))
            if item is None or not item.versionable:
                raise wire.UnsupportedType("Expected an explicitly registered Java Versionable value")
        # Do not allow nested controls as application data.
        self._operand = True
        try:
            super().write(value, depth)
        finally:
            self._operand = False

    def _write_entries(self, operand: _Entries, depth: int) -> None:
        if not isinstance(operand.entries, dict):
            raise wire.UnsupportedType("Expected a POF processor map")
        self.consume(depth)
        self.packed(wire._MAP)
        self.packed(len(operand.entries))
        seen: dict[bytes, object] = {}
        for key, value in operand.entries.items():
            PofSerializer._check_key(key)
            start = len(self.data)
            self._write_operand(key, depth + 1)
            encoded = bytes(self.data[start:])
            if encoded in seen:
                raise wire.PofError("Duplicate POF processor key")
            seen[encoded] = key
            self._write_operand(value, depth + 1, operand.versionable)
        for encoded, key in seen.items():
            self._context._validate_key(key, wire._MARKER + encoded)

    def write(self, value: object, depth: int = 0) -> None:
        if self._operand:
            super().write(value, depth)
        elif isinstance(value, _Operand):
            if value.key:
                PofSerializer._check_key(value.value)
            start = len(self.data)
            self._write_operand(value.value, depth, value.versionable)
            if value.key:
                self._context._validate_key(value.value, wire._MARKER + bytes(self.data[start:]))
        elif type(value) is a.QueryRecorder:
            if depth or self.query:
                raise wire.UnsupportedType("Expected a standalone POF QueryRecorder with EXPLAIN or TRACE")
            mode = value._record_type()
            wire._Writer.write(self, _record(251, wire.Int32(mode.value)), depth)
        elif isinstance(value, _Entries):
            self._write_entries(value, depth)
        elif isinstance(value, (CompositeUpdater, UniversalUpdater, p.PropertyManipulator)):
            wire._Writer.write(self, _manipulator(value), depth)
        elif type(value) in _pof_ai._DISTANCES:
            wire._Writer.write(self, _record(_pof_ai._DISTANCES[type(value)]), depth)
        elif type(value) is f._PartitionSet:
            wire._Writer.write(self, _partition_set(value), depth)
        elif type(value) is _SemiLiteEventTransformer:
            wire._Writer.write(self, _record(120), depth)
        elif type(value) is f._ExtractorEventTransformer:
            # Java writes an explicit Boolean at index zero for a shared old/new extractor.
            wire._Writer.write(self, _record(121, True, value.extractorNew), depth)
        elif isinstance(value, _CONTROLS):
            if isinstance(value, (f.MapEventFilter, *f._EVENT_SELECTORS)):
                if (self.query or depth) and value is not self._event_child:
                    raise ValueError("Event selector requires a standalone listener")
            previous = self._event_child
            mapped = _control(value, self.query and depth == 0)
            self._event_child = (
                mapped.properties[0][1] if type(value) in (f._EventProjection, f.SemiLiteEventFilter) else None
            )
            try:
                # Only records constructed by these mappings may use reserved IDs.
                wire._Writer.write(self, mapped, depth)
            finally:
                self._event_child = previous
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
                    self._context._validate_key(item, wire._MARKER + frames[-1])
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
    """Preserve the list and Decimal API for operation results."""

    _in_record = False

    def read_value(self, tag: int, depth: int) -> object:
        if self._in_record:
            return super().read_value(tag, depth)
        if tag == wire._ARRAY:  # TopNAggregator
            return [self.read(depth + 1) for _ in range(self.count())]
        if tag in wire._DECIMALS:
            return self.decimal(tag).value
        return super().read_value(tag, depth)

    def read_record(self, type_id: int, version: int, depth: int) -> object:
        if type_id == 260 and depth == 0:
            from ._pof_query import query_record

            # A diagnostic report contains only built-in records. Never invoke
            # application readers or apply other aggregate result conversions.
            raw = wire._Reader(self.data, framed=True)
            raw.pos, raw.remaining = self.pos, self.remaining
            result = query_record(raw.read_record(type_id, version, depth))
            self.pos, self.remaining = raw.pos, raw.remaining
            return result
        if type_id == 936:
            fields = []
            for index, _ in self.property_indexes():
                start = self.pos
                value = self.read(depth + 1)
                if index == 0:
                    PofSerializer._check_received_key(
                        value, wire._MARKER + self.data[start : self.pos], self._context._encode
                    )
                fields.append((index, value))
            return _pof_ai.result(wire.UserType(type_id, version, tuple(fields)))
        if type_id in (11, 17):  # NullImplementation.getSet() and getMap()
            if version or self.packed() != -1:
                raise wire.PofError("Invalid POF empty result")
            return [] if type_id == 11 else {}
        # Fields inside registered results follow the application schema.
        if self._in_record:
            return super().read_record(type_id, version, depth)
        self._in_record = True
        try:
            return super().read_record(type_id, version, depth)
        finally:
            self._in_record = False
