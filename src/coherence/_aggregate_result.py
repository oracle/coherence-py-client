# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Decode aggregate maps before Python dictionary equality can discard a row."""

from __future__ import annotations

import json
import math
import re
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Literal

from . import _pof as wire
from .serialization import MAGIC_BYTE, PofSerializer, Serializer, _key_number, _key_object


@dataclass(frozen=True)
class _Plan:
    kind: Literal["group", "reduce", "composite", "long", "double"]
    children: tuple[_Plan | None, ...] = ()
    width: int = 0


def _plan(node: Any, native: bool, depth: int = 0) -> _Plan | None:
    if depth > wire._MAX_DEPTH:
        raise ValueError("Aggregate nesting limit exceeded")
    if native:
        if not isinstance(node, wire.UserType):
            return None
        name: str | int = node.type_id
        fields: Any = dict(node.properties)
        delegate = fields.get(10 if name == 39 else 1)
        children = fields.get(0)
        label = fields.get(0)
        multi = isinstance(label, wire.UserType) and label.type_id == 54
        labels = dict(label.properties).get(0) if multi else None
        children = children.values if isinstance(children, wire.ObjectArray) else children
        labels = labels.values if isinstance(labels, wire.ObjectArray) else labels
    else:
        if not isinstance(node, dict):
            return None
        name = node.get("@class", "").removeprefix("util.")
        delegate, children, label = node.get("aggregator"), node.get("aggregators"), node.get("extractor")
        multi = isinstance(label, dict) and label.get("@class", "").removeprefix("util.") == "extractor.MultiExtractor"
        labels = label.get("extractors") if isinstance(label, dict) and multi else None
    if name in (39, "aggregator.PriorityAggregator"):
        return _plan(delegate, native, depth + 1)
    if name in (34, "aggregator.GroupAggregator"):
        width = 0
        if multi:
            if not isinstance(labels, (list, tuple)) or len(labels) < 2:
                raise ValueError("Invalid compound group extractor")
            width = len(labels)
        return _Plan("group", (_plan(delegate, native, depth + 1),), width)
    if name in (250, "aggregator.ReducerAggregator"):
        return _Plan("reduce")
    if name in (26, "aggregator.CompositeAggregator"):
        if not isinstance(children, (list, tuple)):
            raise ValueError("Invalid composite aggregate children")
        return _Plan("composite", tuple(_plan(child, native, depth + 1) for child in children))
    if not native:
        if name in ("aggregator.LongMin", "aggregator.LongMax", "aggregator.LongSum"):
            return _Plan("long")
        if name in ("aggregator.DoubleMin", "aggregator.DoubleMax", "aggregator.DoubleSum", "aggregator.DoubleAverage"):
            return _Plan("double")
    return None


def aggregate_decoder(
    agent: bytes, codec: Serializer, keys: Iterable[bytes] | None, *, empty_numeric: bool = False
) -> Callable[[bytes], Any] | None:
    """Freeze known contracts from owned request bytes, without application decoding."""
    native = isinstance(codec, PofSerializer)
    if native:
        reader = wire._FrameReader(agent, framed=True)
        node = reader.read()
        if reader.pos != len(agent):
            raise ValueError("Trailing aggregate control bytes")
    else:
        node = json.loads(agent[1:], object_pairs_hook=_key_object, parse_int=_Number, parse_float=_Number)
    plan = _plan(node, native)
    if plan is None:
        return None
    expected = None if keys is None else frozenset(codec._key_identity(k) for k in keys)
    if isinstance(codec, PofSerializer):
        return lambda frame: _pof_result(frame, codec, plan, expected)
    return lambda frame: (
        None
        if empty_numeric and not frame and plan.kind in ("long", "double")
        else _json_result(frame, codec, plan, expected)
    )


def _label(key: object, width: int) -> tuple[Any, ...]:
    if not isinstance(key, list) or len(key) != width:
        raise ValueError("Invalid compound group label")
    return tuple(key)


def _check_key(key: object, result: dict[Any, Any]) -> None:
    try:
        if key in result:
            raise ValueError("Duplicate or colliding aggregate result key")
    except TypeError as error:
        raise ValueError("Unhashable aggregate result key") from error


def _check_identity(identity: bytes, seen: set[bytes], expected: frozenset[bytes] | None) -> None:
    if identity in seen:
        raise ValueError("Duplicate reducer key")
    if expected is not None and identity not in expected:
        raise ValueError("Unexpected reducer key")
    seen.add(identity)


@dataclass(frozen=True)
class _Number:
    # Keep the token until we know whether this number belongs to a key or a value.
    token: str


def _json_frame(node: Any, *, key: bool = False) -> bytes:
    def number(n: _Number) -> Any:
        return _key_number(n.token) if key else json.loads(n.token)

    return MAGIC_BYTE + json.dumps(node, default=number, allow_nan=not key, ensure_ascii=not key).encode()


def _numeric_result(node: Any, kind: str) -> int | float | None:
    if node is None:
        return None
    if kind == "long" and isinstance(node, _Number) and re.fullmatch(r"-?(?:0|[1-9][0-9]*)", node.token):
        number = int(node.token)
        if -(1 << 63) <= number < 1 << 63:
            return number
    if kind == "double":
        if isinstance(node, str) and node in ("NaN", "Infinity", "-Infinity"):
            return float(node)
        if isinstance(node, _Number):
            number_float = float(node.token)
            if math.isfinite(number_float):
                return number_float
    raise ValueError("Invalid JSON numeric aggregate result")


def _json_result(frame: bytes, codec: Serializer, plan: _Plan, expected: frozenset[bytes] | None) -> Any:
    if not frame.startswith(MAGIC_BYTE):
        raise ValueError("Invalid JSON aggregate result")
    root = json.loads(frame[1:].decode(), object_pairs_hook=_key_object, parse_int=_Number, parse_float=_Number)
    seen: dict[int, set[bytes]] = {}
    budget = wire._Budget()

    def validate(node: Any, shape: _Plan | None, depth: int) -> None:
        budget.consume(depth)
        if shape is None:
            return
        if shape.kind in ("long", "double"):
            _numeric_result(node, shape.kind)
            return
        if shape.kind == "composite":
            if not isinstance(node, list) or len(node) != len(shape.children):
                raise ValueError("Invalid composite aggregate result")
            for item, child in zip(node, shape.children, strict=True):
                validate(item, child, depth + 1)
            return
        if not isinstance(node, dict) or not isinstance(node.get("entries"), list):
            raise ValueError("Expected aggregate map entries")
        for entry in node["entries"]:
            budget.consume(depth + 1)
            if not isinstance(entry, dict):
                raise ValueError("Expected aggregate map entry")
            if shape.kind == "reduce":
                if entry.get("key") is None:
                    raise ValueError("Missing reducer key")
                raw = _json_frame(entry["key"], key=True)
                _check_identity(codec._key_identity(raw), seen.setdefault(id(shape), set()), expected)
            elif shape.width:
                _label(entry.get("key"), shape.width)
            validate(entry.get("value"), shape.children[0] if shape.children else None, depth + 1)

    # Check the complete known structure before a leaf or key invokes application code.
    validate(root, plan, 0)

    def visit(node: Any, shape: _Plan | None) -> Any:
        if shape is None:
            return codec.deserialize_result(_json_frame(node))
        if shape.kind in ("long", "double"):
            return _numeric_result(node, shape.kind)
        if shape.kind == "composite":
            if not isinstance(node, list) or len(node) != len(shape.children):
                raise ValueError("Invalid composite aggregate result")
            return [visit(item, child) for item, child in zip(node, shape.children, strict=True)]
        if not isinstance(node, dict) or not isinstance(node.get("entries"), list):
            raise ValueError("Expected aggregate map entries")
        rows: list[tuple[tuple[Any, ...], Any]] = []
        result: dict[Any, Any] = OrderedDict() if node.get("@ordered") is True else {}
        for entry in node["entries"]:
            if not isinstance(entry, dict):
                raise ValueError("Expected aggregate map entry")
            # Java can omit a null projected value or a null group label. A
            # reducer key identifies a cache entry and can never be absent.
            if shape.kind == "reduce":
                if entry.get("key") is None:
                    raise ValueError("Missing reducer key")
                raw = _json_frame(entry["key"], key=True)
                identity = codec._key_identity(raw)
                key = codec.deserialize_key(raw)
                if codec._key_identity(codec.serialize_key(key)) != identity:
                    raise ValueError("Non-reproducible JSON reducer key")
            else:
                key = codec.deserialize_result(_json_frame(entry.get("key")))
            if shape.width:
                rows.append((_label(key, shape.width), visit(entry.get("value"), shape.children[0])))
            else:
                _check_key(key, result)
                result[key] = visit(entry.get("value"), shape.children[0] if shape.children else None)
        return rows if shape.width else result

    return visit(root, plan)


def _pof_result(frame: bytes, codec: PofSerializer, plan: _Plan, expected: frozenset[bytes] | None) -> Any:
    from ._pof_controls import ResultReader
    from .pof import PofContext

    structural = wire._FrameReader(frame, framed=True)
    seen: dict[int, set[bytes]] = {}

    def validate(shape: _Plan | None, depth: int) -> None:
        if shape is None:
            structural.read(depth)
            return
        structural.consume(depth)
        tag = structural.packed()
        if shape.kind == "composite":
            if tag not in (wire._ARRAY, wire._COLLECTION) or structural.count() != len(shape.children):
                raise wire.PofError("Invalid composite aggregate result")
            for child in shape.children:
                validate(child, depth + 1)
            return
        if tag == 17:
            if structural.packed() != 0 or structural.packed() != -1:
                raise wire.PofError("Invalid POF empty result")
            return
        if tag != wire._MAP:
            raise wire.PofError("Expected aggregate map")
        for _ in range(structural.count(2)):
            start = structural.pos
            label = structural.read(depth + 1)
            if shape.kind == "reduce":
                raw = wire._MARKER + frame[start : structural.pos]
                if raw == wire._MARKER + wire._packed_bytes(wire._NULL):
                    raise wire.PofError("Missing reducer key")
                _check_identity(raw, seen.setdefault(id(shape), set()), expected)
            elif shape.width:
                values = list(label.values) if isinstance(label, wire.ObjectArray) else label
                _label(values, shape.width)
            validate(shape.children[0] if shape.children else None, depth + 1)

    validate(plan, 0)
    if structural.pos != len(frame):
        raise wire.PofError("Trailing data after POF aggregate result")
    # Share one application reader and its budgets with all leaves after raw validation.
    reader = ResultReader(codec._context or PofContext(), frame)

    def visit(shape: _Plan | None, depth: int) -> Any:
        if shape is None:
            return reader.read(depth)
        reader.consume(depth)
        tag = reader.packed()
        if shape.kind == "composite":
            if tag not in (wire._ARRAY, wire._COLLECTION) or reader.count() != len(shape.children):
                raise wire.PofError("Invalid composite aggregate result")
            return [visit(child, depth + 1) for child in shape.children]
        if tag == 17:  # NullImplementation.getMap()
            empty = reader.read_value(tag, depth)
            return [] if shape.width else empty
        if tag != wire._MAP:
            raise wire.PofError("Expected aggregate map")
        rows: list[tuple[tuple[Any, ...], Any]] = []
        result: dict[Any, Any] = {}
        for _ in range(reader.count(2)):
            start = reader.pos
            key = reader.read(depth + 1)
            if shape.kind == "reduce":
                raw = wire._MARKER + frame[start : reader.pos]
                codec._check_received_key(key, raw, codec._encode)
            if shape.width:
                rows.append((_label(key, shape.width), visit(shape.children[0], depth + 1)))
            else:
                _check_key(key, result)
                result[key] = visit(shape.children[0] if shape.children else None, depth + 1)
        return rows if shape.width else result

    result = visit(plan, 0)
    if reader.pos != len(frame):
        raise wire.PofError("Trailing data after POF aggregate result")
    return result
