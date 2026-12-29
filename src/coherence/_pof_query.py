# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Strict decoding of SimpleQueryRecord and its nested built-in POF records."""

from typing import Any

from . import _pof as wire
from .aggregator import IndexLookupRecord, QueryPartial, QueryRecord, QueryRecorder, QueryStep, RecordType


def _fields(value: object, type_id: int, count: int) -> dict[int, Any]:
    if not isinstance(value, wire.UserType) or value.type_id != type_id or value.version != 0:
        raise wire.PofError(f"Expected POF query record type {type_id} version 0")
    result = {}
    for index, field in value.properties:
        if index >= count:
            raise wire.PofError(f"Unexpected property {index} in POF query record type {type_id}")
        result[index] = field.value if isinstance(field, wire.Compact) else field
    return result


def _number(value: object, *, duration: bool = False) -> int:
    if isinstance(value, wire.Int32) or (duration and isinstance(value, wire.Int64)):
        return value.value
    raise wire.PofError("Expected a POF query record integer")


def _collection(value: object) -> list[Any]:
    if not isinstance(value, list):
        raise wire.PofError("Expected a POF query record collection")
    return value


def _lookup(value: object) -> IndexLookupRecord:
    fields = _fields(value, 263, 3)
    extractor, index, ordered = fields.get(0), fields.get(1), fields.get(2, False)
    if not isinstance(extractor, str) or not isinstance(index, (str, type(None))) or not isinstance(ordered, bool):
        raise wire.PofError("Invalid POF query index lookup")
    return IndexLookupRecord(extractor, index, ordered)


def _step(value: object) -> QueryStep:
    fields = _fields(value, 262, 7)
    if not isinstance(fields.get(0), str):
        raise wire.PofError("Missing POF query step description")
    return QueryStep(
        filter=fields[0],
        efficiency=_number(fields.get(1, wire.Int32(0))),
        key_set_size_pre=_number(fields.get(2, wire.Int32(0))),
        key_set_size_post=_number(fields.get(3, wire.Int32(0))),
        duration_millis=_number(fields.get(4, wire.Int32(0)), duration=True),
        index_lookup_records=tuple(_lookup(item) for item in _collection(fields.get(5))),
        sub_steps=tuple(_step(child) for child in _collection(fields.get(6))),
    )


def _gaps(count: int, gaps: wire.Int32Array) -> frozenset[int]:
    current = 0
    selected = set()
    for gap in gaps.values:
        current += gap
        if gap < 0 or current >= count or current in selected:
            raise wire.PofError("Invalid query partition gap")
        selected.add(current)
    return frozenset(selected)


def _bitset(count: int, mask: wire.Int64Array) -> frozenset[int]:
    if len(mask.values) != (count + 63) // 64:
        raise wire.PofError("Invalid query partition mask length")
    selected = set()
    for i, word in enumerate(mask.values):
        bits = word & ((1 << 64) - 1)
        while bits:
            bit = bits.bit_length() - 1
            if i * 64 + bit >= count:
                raise wire.PofError("Invalid query partition bit")
            selected.add(i * 64 + bit)
            bits ^= 1 << bit
    return frozenset(selected)


def _partitions(value: object) -> tuple[int, frozenset[int]]:
    """Decode PartitionSet's empty, delta, bitset and full representations."""
    fields = _fields(value, 171, 4)
    count = _number(fields.get(0))
    mode = _number(fields.get(1, wire.Int32(0)))
    # MARKED_ALL can expand to the full set from a few bytes. Partials share
    # this bound because their masks must be disjoint in the same service.
    if count < 1 or count > wire._MAX_VALUES:
        raise wire.LimitError("Invalid query partition count")
    if mode in (0, 3) and 2 not in fields and 3 not in fields:
        return count, frozenset(range(count if mode else 0))
    if mode == 1 and isinstance(fields.get(2), wire.Int32Array) and 3 not in fields:
        return count, _gaps(count, fields[2])
    if mode == 2 and isinstance(fields.get(3), wire.Int64Array) and 2 not in fields:
        return count, _bitset(count, fields[3])
    raise wire.PofError("Invalid query partition representation")


def query_record(value: object) -> QueryRecord:
    fields = _fields(value, 260, 2)
    mode = _number(fields.get(0))
    if mode not in (0, 1):
        raise wire.PofError("Expected EXPLAIN or TRACE in POF query result")
    results: list[QueryPartial] = []
    seen: set[int] = set()
    for item in _collection(fields.get(1)):
        partial = _fields(item, 261, 2)
        count, partitions = _partitions(partial.get(0))
        if (results and results[0].partition_count != count) or not seen.isdisjoint(partitions):
            raise wire.PofError("Inconsistent partition masks in query results")
        seen.update(partitions)
        steps = tuple(_step(step) for step in _collection(partial.get(1)))
        results.append(QueryPartial(count, partitions, steps))
    return QueryRecord(RecordType(mode), tuple(results))


def record_mode(aggregator: object, wire_format: str, keys: object = None) -> RecordType | None:
    if wire_format != "pof" or type(aggregator) is not QueryRecorder:
        return None
    if keys is not None:
        raise wire.UnsupportedType("Explicit key sets are unsupported for POF QueryRecorder")
    return aggregator._record_type()


def decode_record(data: bytes, expected: RecordType) -> QueryRecord:
    """Validate even the root type before invoking any registered application code."""
    result = query_record(wire.decode(data))
    if result.type is not expected:
        raise wire.PofError(f"Expected a {expected.name} query record")
    return result
