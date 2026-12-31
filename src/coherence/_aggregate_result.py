# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Decode aggregate maps before Python dictionary equality can discard a row."""

from __future__ import annotations

import json
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Literal

from . import _pof as wire
from .aggregator import CompositeAggregator, GroupAggregator, PriorityAggregator, ReducerAggregator
from .extractor import MultiExtractor
from .serialization import MAGIC_BYTE, PofSerializer, Serializer, _key_number, _key_object


@dataclass(frozen=True)
class _Plan:
    kind: Literal["group", "reduce", "composite"]
    children: tuple[_Plan | None, ...] = ()
    width: int = 0


def _plan(agent: object, depth: int = 0) -> _Plan | None:
    if depth > wire._MAX_DEPTH:
        raise ValueError("Aggregate nesting limit exceeded")
    if isinstance(agent, PriorityAggregator):
        return _plan(agent.aggregator, depth + 1)
    if isinstance(agent, GroupAggregator):
        label = agent.extractor
        width = len(label.extractors) if isinstance(label, MultiExtractor) else 0
        return _Plan("group", (_plan(agent.aggregator, depth + 1),), width)
    if isinstance(agent, ReducerAggregator):
        return _Plan("reduce")
    if isinstance(agent, CompositeAggregator):
        children = tuple(_plan(a, depth + 1) for a in agent.aggregators)
        return _Plan("composite", children)
    return None


def aggregate_decoder(agent: object, codec: Serializer, keys: Iterable[bytes] | None) -> Callable[[bytes], Any] | None:
    """Freeze the result shape and the exact keys already serialized for the request."""
    plan = _plan(agent)
    if plan is None:
        return None
    expected = None if keys is None else frozenset(codec._key_identity(k) for k in keys)
    if isinstance(codec, PofSerializer):
        return lambda frame: _pof_result(frame, codec, plan, expected)
    return lambda frame: _json_result(frame, codec, plan, expected)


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


def _json_result(frame: bytes, codec: Serializer, plan: _Plan, expected: frozenset[bytes] | None) -> Any:
    if not frame.startswith(MAGIC_BYTE):
        raise ValueError("Invalid JSON aggregate result")
    root = json.loads(frame[1:].decode(), object_pairs_hook=_key_object, parse_int=_Number, parse_float=_Number)

    def visit(node: Any, shape: _Plan | None) -> Any:
        if shape is None:
            return codec.deserialize_result(_json_frame(node))
        if shape.kind == "composite":
            if not isinstance(node, list) or len(node) != len(shape.children):
                raise ValueError("Invalid composite aggregate result")
            return [visit(item, child) for item, child in zip(node, shape.children, strict=True)]
        if not isinstance(node, dict) or not isinstance(node.get("entries"), list):
            raise ValueError("Expected aggregate map entries")
        rows: list[tuple[tuple[Any, ...], Any]] = []
        result: dict[Any, Any] = OrderedDict() if node.get("@ordered") is True else {}
        seen: set[bytes] = set()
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
                _check_identity(identity, seen, expected)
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

    # Share one reader and its depth, size and value budgets with all leaves.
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
        seen: set[bytes] = set()
        for _ in range(reader.count(2)):
            start = reader.pos
            key = reader.read(depth + 1)
            if shape.kind == "reduce":
                raw = wire._MARKER + frame[start : reader.pos]
                _check_identity(raw, seen, expected)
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
