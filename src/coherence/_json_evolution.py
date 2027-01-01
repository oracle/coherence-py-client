# Copyright (c) 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Owned future fields for explicitly declared JSON value models."""

from __future__ import annotations

import json
from copy import copy
from dataclasses import dataclass
from json.scanner import py_make_scanner  # type: ignore[attr-defined]
from types import MemberDescriptorType
from typing import Any, Callable, ClassVar, Self

import jsonpickle

_MAX_BYTES = 16 * 1024 * 1024
_MAX_VALUES = 100_000
_MAX_DEPTH = 64
_STATE = "_coherence_json_state"


class JsonEvolvable:
    """Opt-in JSON value model. Declare Python attributes in ``json_fields``.

    Register the class with ``proxy`` before creating a session. Decoding bypasses
    constructors and retains unknown properties without invoking their codecs.
    Missing known fields stay absent. Unknown fields belong to the decoded value;
    reconstructing an object from its known attributes does not transfer them.
    """

    __slots__ = (_STATE,)
    json_fields: ClassVar[tuple[str, ...]] = ()

    def with_changes(self, **changes: Any) -> Self:
        """Shallow-copy known attributes and retain the owned future fields."""
        self._check_fields(changes)
        value = copy(self)
        for name, item in changes.items():
            setattr(value, name, item)
        return value

    def without_fields(self, *names: str) -> Self:
        """Remove declared properties; this differs from writing explicit null."""
        self._check_fields(names)
        value = copy(self)
        for name in names:
            if hasattr(value, name):
                delattr(value, name)
        return value

    def _check_fields(self, names: Any) -> None:
        state = getattr(self, _STATE, None)
        fields = {name for name, _ in state.schema.fields} if isinstance(state, _State) else set(self.json_fields)
        if any(name not in fields for name in names):
            raise ValueError("Only declared JSON evolution fields may be changed")


@dataclass(frozen=True)
class _Schema:
    cls: type[JsonEvolvable]
    alias: str
    fields: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class _State:
    schema: _Schema
    unknown: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class _Number:
    token: str


class _String(str):
    # Java's JSON format can distinguish a single escaped Character from a String.
    # Preserve the received token, including its escapes, in unread values.
    token: str

    def __new__(cls, value: str, token: str) -> _String:
        result = super().__new__(cls, value)
        result.token = token
        return result


@dataclass(frozen=True)
class _Object:
    pairs: list[tuple[str, Any]]


@dataclass(frozen=True)
class _Input:
    node: _Object
    schema: _Schema


@dataclass(frozen=True)
class _Raw:
    text: str


def _check_hooks(cls: type[Any]) -> None:
    if jsonpickle.handlers.get(cls) is not None:
        raise TypeError("JsonEvolvable does not support custom jsonpickle handlers")
    for base in cls.__mro__:
        if base in (object, JsonEvolvable):
            continue
        if any(
            name in base.__dict__
            for name in ("__getstate__", "__setstate__", "__reduce__", "__reduce_ex__", "__copy__", "__deepcopy__")
        ):
            raise TypeError("JsonEvolvable does not support custom state hooks")


def schema(cls: type[Any], alias: str, mappings: Any) -> _Schema:
    _check_hooks(cls)
    if not isinstance(alias, str) or not alias:
        raise ValueError("JSON evolution requires a nonempty string alias")
    names = cls.json_fields
    if (
        not isinstance(names, tuple)
        or any(not isinstance(name, str) or not name.isidentifier() or name.startswith("_") for name in names)
        or len(set(names)) != len(names)
    ):
        raise ValueError("json_fields must be a tuple of distinct public attribute names")
    fields = tuple((name, mappings.get(name, name)) for name in names)
    if any(not isinstance(wire, str) or not wire or wire.startswith(("@", "py/")) for _, wire in fields):
        raise ValueError("Invalid JSON evolution wire field name")
    if len({wire for _, wire in fields}) != len(fields):
        raise ValueError("Colliding JSON evolution field mappings")
    for name in names:
        for base in cls.__mro__:
            if name in base.__dict__ and not isinstance(base.__dict__[name], MemberDescriptorType):
                raise TypeError("JSON evolution fields require stored attributes without class defaults or descriptors")
    return _Schema(cls, alias, fields)


def _constant(token: str) -> Any:
    raise ValueError("Nonfinite JSON evolution number")


def _load(text: str) -> Any:
    try:
        decoder = json.JSONDecoder(object_pairs_hook=_Object, parse_int=_Number, parse_float=_Number)

        def string(source: str, start: int, strict: bool) -> tuple[str, int]:
            value, end = json.decoder.scanstring(source, start, strict)  # type: ignore[attr-defined]
            return _String(value, source[start - 1 : end]), end

        decoder.parse_string = string  # type: ignore[attr-defined]
        decoder.scan_once = py_make_scanner(decoder)  # type: ignore[attr-defined]
        return decoder.decode(text)
    except RecursionError as error:
        raise ValueError("JSON evolution nesting limit exceeded") from error


def _validate(node: Any) -> None:
    pending = [(node, 0)]
    count = 0
    while pending:
        item, depth = pending.pop()
        count += 1
        if count > _MAX_VALUES or depth > _MAX_DEPTH:
            raise ValueError("JSON evolution value or nesting limit exceeded")
        if isinstance(item, _Object):
            names = [name for name, _ in item.pairs]
            if len(set(names)) != len(names):
                raise ValueError("Duplicate JSON evolution property")
            for name, child in item.pairs:
                if name.startswith("py/"):
                    raise ValueError("Python object metadata is not JSON evolution data")
                name.encode("utf-8")
                pending.append((child, depth + 1))
        elif isinstance(item, list):
            pending.extend((child, depth + 1) for child in item)
        elif isinstance(item, str):
            item.encode("utf-8")
        elif isinstance(item, float):
            # The parser uses _Number for every ordinary number; these are NaN/Infinity.
            _constant(str(item))


def _dump(node: Any) -> str:
    if isinstance(node, _String):
        return node.token
    if isinstance(node, (_Number, _Raw)):
        return node.token if isinstance(node, _Number) else node.text
    if isinstance(node, _Object):
        return "{" + ", ".join(json.dumps(k) + ": " + _dump(v) for k, v in node.pairs) + "}"
    if isinstance(node, dict):
        return "{" + ", ".join(json.dumps(k) + ": " + _dump(v) for k, v in node.items()) + "}"
    if isinstance(node, list):
        return "[" + ", ".join(_dump(v) for v in node) + "]"
    return json.dumps(node)


def prepare(text: str, schemas: dict[str, _Schema], aliases: Any) -> Any:
    node = _load(text)

    def visit(item: Any) -> Any:
        if isinstance(item, _Object):
            # Inspect every alias before collapsing duplicate object members.
            candidates = [schemas[v] for k, v in item.pairs if k == "@class" and isinstance(v, str) and v in schemas]
            if candidates:
                if len(text.encode()) > _MAX_BYTES:
                    raise ValueError("JSON evolution byte limit exceeded")
                _validate(item)
                return _Input(item, candidates[0])
            metadata = dict(item.pairs).get("@class")
            if isinstance(metadata, str) and metadata not in aliases and "map" not in metadata.lower():
                return json.loads(_dump(item))
            return {k: visit(v) for k, v in item.pairs}
        if isinstance(item, list):
            return [visit(v) for v in item]
        if isinstance(item, _Number):
            return json.loads(item.token)
        if isinstance(item, _String):
            return str(item)
        return item

    try:
        return visit(node)
    except RecursionError as error:
        raise ValueError("JSON evolution nesting limit exceeded") from error


def check_key(text: str, schemas: dict[str, _Schema], aliases: Any) -> None:
    """Reject evolution aliases revealed by a custom encoder, without decoding keys."""
    pending = [prepare(text, schemas, aliases)]
    while pending:
        item = pending.pop()
        if isinstance(item, _Input):
            raise TypeError("JsonEvolvable is a value model, not a cache key")
        if isinstance(item, dict):
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)


def restore(value: _Input, restore_field: Callable[[str], Any]) -> JsonEvolvable:
    binding = value.schema
    _check_hooks(binding.cls)
    known = {wire: name for name, wire in binding.fields}
    result = object.__new__(binding.cls)
    unknown = []
    for wire, node in value.node.pairs:
        if wire == "@class":
            continue
        if wire in known:
            object.__setattr__(result, known[wire], restore_field(_dump(node)))
        else:
            unknown.append((wire, _dump(node)))
    object.__setattr__(result, _STATE, _State(binding, tuple(unknown)))
    return result


def flatten(value: JsonEvolvable, binding: _Schema, flatten_field: Callable[[Any], Any]) -> _Raw:
    _check_hooks(type(value))
    state = getattr(value, _STATE, None)
    if state is not None and (not isinstance(state, _State) or state.schema != binding):
        raise ValueError("JSON evolution data belongs to a different alias or field mapping")
    names = {name for name, _ in binding.fields}
    attributes = set(getattr(value, "__dict__", {}))
    for base in type(value).__mro__:
        attributes.update(
            name
            for name, field in base.__dict__.items()
            if isinstance(field, MemberDescriptorType) and name != _STATE and hasattr(value, name)
        )
    if any(name not in names for name in attributes):
        raise ValueError("Undeclared JSON evolution attribute")
    fields: dict[str, Any] = {"@class": binding.alias}
    # Unknown fields are immutable text, never passed to application codecs.
    if state is not None:
        for metadata in (True, False):
            fields.update((wire, _Raw(text)) for wire, text in state.unknown if wire.startswith("@") == metadata)
    for name, wire in binding.fields:
        if hasattr(value, name):
            item = getattr(value, name)
            _check_containers(item, set())
            fields[wire] = flatten_field(item)
    text = _dump(fields)
    if len(text.encode()) > _MAX_BYTES:
        raise ValueError("JSON evolution byte limit exceeded")
    _validate(_load(text))
    return _Raw(text)


def _check_containers(value: Any, active: set[int]) -> None:
    if not isinstance(value, (dict, list, tuple)):
        return
    if id(value) in active or len(active) > _MAX_DEPTH:
        raise ValueError("Cyclic or deeply nested JSON evolution container")
    active.add(id(value))
    try:
        if isinstance(value, dict) and any(not isinstance(key, str) for key in value):
            raise TypeError("JSON evolution objects require string property names")
        for child in value.values() if isinstance(value, dict) else value:
            _check_containers(child, active)
    finally:
        active.remove(id(value))


def encode(value: Any) -> str:
    """Use jsonpickle's usual backend unless owned raw fields need to be emitted."""
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, _Raw):
            return _dump(value)
        if isinstance(item, dict):
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
    return jsonpickle.backend.json.encode(value)
