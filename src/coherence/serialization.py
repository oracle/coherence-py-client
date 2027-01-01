# Copyright (c) 2022, 2026, Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

from __future__ import annotations

import collections
import json
from abc import ABC, abstractmethod
from copy import copy
from decimal import Decimal
from functools import cache
from threading import Lock
from types import MappingProxyType
from typing import Any, Callable, Dict, Final, Iterable, Type, TypeVar, cast

import jsonpickle

from . import _json_controls, _json_evolution, _pof
from ._json_evolution import JsonEvolvable as JsonEvolvable
from .pof import GraphRecord, PofContext, PofFrame, _ValueReader, _ValueWriter, _VectorValue

T = TypeVar("T", covariant=True)

_BIG_DEC_ALIAS: Final[str] = "math.BigDec"
_BIG_INT_ALIAS: Final[str] = "math.BigInt"

_META_CLASS: Final[str] = "@class"
_META_VERSION: Final[str] = "@version"
_META_ENUM: Final[str] = "enum"
_META_ORDERED: Final[str] = "@ordered"

_JSON_KEY = "key"
_JSON_VALUE = "value"
_JSON_ENTRIES = "entries"

_JSON_PICKLE_OBJ = "py/object"

MAGIC_BYTE: Final[bytes] = b"\x15"

# Decorators set defaults for future serializers. Capture both directions together.
_registration_lock = Lock()
_type_to_alias: Final[Dict[Type[Any], str]] = {}
"""A mapping of proxied Python types to their alias."""

_alias_to_type: Final[Dict[str, Type[Any]]] = {}
"""A mapping of aliases to their proxied Python type."""

_attribute_mappings: Final[Dict[Type[Any], MappingProxyType[str, str]]] = {}
"""A mapping of object attributes that require a different name when serialized/deserialized."""

_attribute_mappings_rev: Final[Dict[Type[Any], MappingProxyType[str, str]]] = {}
"""The same mapping as _attribute_mappings, but in reverse for deserialization."""


class _JsonBindings:
    """One snapshot shared by the JSON encoder and decoder, including nested objects."""

    def __init__(self) -> None:
        with _registration_lock:
            self.aliases = MappingProxyType(_type_to_alias.copy())
            self.types = MappingProxyType(_alias_to_type.copy())
            self.fields = MappingProxyType(_attribute_mappings.copy())
            self.reverse_fields = MappingProxyType(_attribute_mappings_rev.copy())
        self.evolution = {
            cls: _json_evolution.schema(cls, alias, self.fields.get(cls, {}))
            for cls, alias in self.aliases.items()
            if issubclass(cls, JsonEvolvable)
        }
        self.evolution_aliases = {binding.alias: binding for binding in self.evolution.values()}


class Serializer(ABC):
    @abstractmethod
    def serialize(self, obj: object) -> bytes:
        """documentation"""

    @abstractmethod
    def deserialize(self, value: bytes) -> T:  # type: ignore
        """documentation"""

    def deserialize_result(self, value: bytes) -> Any:
        """Decode a result returned by a server operation."""
        return self.deserialize(value)

    def _serialize_index(self, extractor: object) -> bytes:
        return self.serialize_control(extractor)

    def _serialize_predicate(self, predicate: object, *, query: bool = False) -> bytes:
        from .filter import _EVENT_SELECTORS, MapEventFilter

        if isinstance(predicate, (MapEventFilter, *_EVENT_SELECTORS)):
            raise ValueError("Event selector requires a standalone listener")
        frame = self.serialize_control(predicate, query=query)
        if self.format == "json":
            _json_controls.validate_control(frame[1:], root="filter", query=query)
        return frame

    def _serialize_comparator(self, comparator: object) -> bytes:
        frame = self.serialize_control(comparator)
        if self.format == "json":
            _json_controls.validate_control(frame[1:], root="comparator")
        return frame

    def serialize_control(self, control: object, *, query: bool = False) -> bytes:
        """Serialize a server operation separately from application values."""
        from .aggregator import EntryAggregator
        from .filter import (
            _EVENT_SELECTORS,
            ArrayFilter,
            InKeySetFilter,
            KeyAssociatedFilter,
            MapEventFilter,
            NotFilter,
            PartitionedFilter,
            PriorityFilter,
            _PageFilter,
        )
        from .processor import EntryProcessor

        # Key restrictions are valid only at the root of a backing-map query.
        pending = [control]
        seen: set[int] = set()
        while pending:
            item = pending.pop()
            if id(item) in seen:
                continue
            seen.add(id(item))
            if isinstance(item, (MapEventFilter, *_EVENT_SELECTORS)) and (query or item is not control):
                raise ValueError("Event selector requires a standalone listener")
            if isinstance(item, (InKeySetFilter, KeyAssociatedFilter, PartitionedFilter, _PageFilter)):
                if not query or item is not control:
                    raise ValueError(f"{type(item).__name__} is query-only and must be outermost")
                if isinstance(item, (KeyAssociatedFilter, PartitionedFilter)):
                    item._validate()
                pending.append(item.filter)
            elif isinstance(item, (EntryProcessor, EntryAggregator)):
                for name in ("filter", "processor", "aggregator"):
                    pending.append(getattr(item, name, None))
                for name in ("processors", "aggregators"):
                    pending.extend(getattr(item, name, ()) or ())
            elif isinstance(item, (MapEventFilter, NotFilter, PriorityFilter)):
                pending.append(getattr(item, "filter", None))
            elif isinstance(item, ArrayFilter):
                pending.extend(getattr(item, "filters", ()) or ())
        return self.serialize(control)

    def serialize_key(self, key: object) -> bytes:
        """Encode one cache key for an RPC."""
        return self.serialize(key)

    def _key_identity(self, frame: bytes) -> bytes:
        """Identity of a serialized key, before decoding it as an application object."""
        if not frame:
            raise ValueError("Missing cache key")
        return frame

    def serialize_keys(self, keys: Iterable[object]) -> list[bytes]:
        """Encode all keys before constructing a bulk request."""
        return [self.serialize_key(key) for key in keys]

    def _read_keys(self, keys: Iterable[object]) -> list[bytes]:
        return self.serialize_keys(keys)

    def deserialize_key(self, data: bytes) -> Any:
        """Decode one returned cache key."""
        return self.deserialize(data)

    @property
    def format(self) -> str:
        return self._ser_format

    def __init__(self, ser_format: str):
        self._ser_format = ser_format

    def __str__(self) -> str:
        return f"Serializer(format={self.format})"


def _key_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON key field")
    return result


def _key_number(token: str) -> float | int:
    # Reject spellings that would round or alias a different numeric token.
    number = float(token) if any(c in token for c in ".eE") else int(token)
    if str(number) != token:
        raise ValueError("Non-reproducible JSON key number")
    return number


class JSONSerializer(Serializer):
    """Use the aliases and field names registered when this serializer was created."""

    SER_FORMAT = "json"

    def __init__(self, *, _bindings: _JsonBindings | None = None) -> None:
        super().__init__(JSONSerializer.SER_FORMAT)
        bindings = _bindings or _JsonBindings()
        self._bindings = bindings
        self._pickler = JavaProxyPickler(bindings)
        self._unpickler = JavaProxyUnpickler(bindings=bindings)

    def serialize_control(self, control: object, *, query: bool = False) -> bytes:
        frame = super().serialize_control(control, query=query)
        _json_controls.validate_control(frame[len(MAGIC_BYTE) :], root="filter" if query else "root", query=query)
        return frame

    def _serialize_index(self, extractor: object) -> bytes:
        frame = super().serialize_control(extractor)
        _json_controls.validate_control(frame[len(MAGIC_BYTE) :], root="extractor")
        return frame

    def _to_json_from_object(self, obj: object) -> str:
        if not self._bindings.evolution:
            return jsonpickle.encode(obj, context=self._pickler)
        return _json_evolution.encode(self._pickler.flatten(obj))

    def serialize(self, obj: object) -> bytes:
        jsn: str = self._to_json_from_object(obj)
        b: bytes = MAGIC_BYTE + jsn.encode()
        return b

    def serialize_key(self, key: object) -> bytes:
        if not self._bindings.evolution:
            return self.serialize(key)
        pickler = JavaProxyPickler(self._bindings, evolution=False)
        text = _json_evolution.encode(pickler.flatten(key))
        if self._bindings.evolution:
            _json_evolution.check_key(text, self._bindings.evolution_aliases, self._bindings.types)
        return MAGIC_BYTE + text.encode()

    def deserialize_key(self, data: bytes) -> Any:
        if not self._bindings.evolution:
            return self.deserialize(data)
        unpickler = JavaProxyUnpickler(bindings=self._bindings, evolution=False)
        if not data.startswith(MAGIC_BYTE):
            raise ValueError("Invalid JSON key format")
        return self._decode_json(data[1:].decode(), unpickler)

    def _key_identity(self, frame: bytes) -> bytes:
        # Work on the wire document, before jsonpickle can turn a tagged
        # BigInteger into an int or apply a registered class's equality.
        # Preserve member order and all fields, normalizing only whitespace
        # and string escapes (including literal UTF-8 vs surrogate pairs).
        if not frame.startswith(MAGIC_BYTE):
            raise ValueError("Invalid JSON key format")
        value = json.loads(
            frame[1:].decode(),
            object_pairs_hook=_key_object,
            parse_int=_key_number,
            parse_float=_key_number,
            parse_constant=_key_number,
        )
        # Strict UTF-8 encoding also rejects lone escaped surrogate code units.
        return MAGIC_BYTE + json.dumps(value, allow_nan=False, ensure_ascii=False).encode()

    def _checked_key(self, frame: bytes, identity: bytes) -> Any:
        key = self.deserialize_key(frame)
        if key is None or self._key_identity(self.serialize_key(key)) != identity:
            raise ValueError("Missing or non-reproducible JSON bulk key")
        return key

    def _public_fields(self, key: object) -> bytes:
        # The public fields of a registered object are its default JSON data.
        # Compare their encodings, independent of __eq__ and the object's
        # __getstate__, which may ignore an identifying field.
        fields = getattr(key, "__dict__", {})
        return self.serialize([[k, v] for k, v in fields.items() if not k.startswith("_")])

    def _batch(self, keys: Iterable[object], *, read: bool) -> list[bytes]:
        frames: dict[bytes, bytes] = {}
        for key in keys:
            frame = self.serialize_key(key)
            identity = self._key_identity(frame)
            decoded = self._checked_key(frame, identity)
            if type(key) is not type(decoded) or (
                type(key) in self._bindings.aliases and self._public_fields(key) != self._public_fields(decoded)
            ):
                raise ValueError("Lossy JSON bulk key")
            if not read and identity in frames:
                raise ValueError("Duplicate JSON bulk key")
            frames.setdefault(identity, frame)
        return list(frames.values())

    def serialize_keys(self, keys: Iterable[object]) -> list[bytes]:
        return self._batch(keys, read=False)

    def _read_keys(self, keys: Iterable[object]) -> list[bytes]:
        return self._batch(keys, read=True)

    def _to_object_from_json(self, json_str: str) -> T:  # type: ignore
        return self._decode_json(json_str, self._unpickler)

    def _decode_json(self, json_str: str, unpickler: JavaProxyUnpickler) -> Any:
        if self._bindings.evolution:
            node = _json_evolution.prepare(json_str, self._bindings.evolution_aliases, self._bindings.types)
            return unpickler.restore(node)
        return jsonpickle.decode(json_str, context=unpickler)

    def deserialize(self, value: bytes) -> T:  # type: ignore
        if isinstance(value, bytes):
            s = value.decode()
            if value.__len__() == 0:  # empty string
                return cast(T, None)
            else:
                if ord(s[0]) == ord(MAGIC_BYTE):
                    r: T = self._to_object_from_json(s[1:])
                    return r
                else:
                    raise ValueError("Invalid JSON serialization format")
        else:
            return cast(T, value)

    def flatten_to_dict(self, o: object) -> dict[Any, Any]:
        jsn = self._to_json_from_object(o)
        d = json.loads(jsn)
        return d

    def restore_to_object(self, the_dict: dict[Any, Any]) -> T:  # type: ignore
        jsn = json.dumps(the_dict)
        o: T = self._to_object_from_json(jsn)
        return o


class _BulkKeys:
    """Per-stream validation against the actual encoded request, never Python equality."""

    def __init__(self, codec: Serializer, frames: Iterable[bytes] | None) -> None:
        self._codec = codec
        self._remaining = None
        if frames is not None:
            self._remaining = {codec._key_identity(f) for f in frames}
        self._seen: set[bytes] = set()

    def check(self, frame: bytes) -> bytes:
        codec = self._codec
        identity = codec._key_identity(frame)
        label = codec.format.upper()
        if self._remaining is not None:
            if identity not in self._remaining:
                raise ValueError(f"Unexpected or duplicate {label} bulk reply key")
            self._remaining.remove(identity)
        elif identity in self._seen:
            raise ValueError(f"Duplicate {label} bulk reply key")
        else:
            self._seen.add(identity)
        return identity

    def decode(self, frame: bytes) -> Any:
        identity = self.check(frame)
        if isinstance(self._codec, JSONSerializer):
            return self._codec._checked_key(frame, identity)
        return self._codec.deserialize_key(frame)


class PofSerializer(Serializer):
    """Opt-in native POF for explicitly typed values and indexed records."""

    SER_FORMAT = "pof"

    def __init__(self, context: PofContext | None = None) -> None:
        super().__init__(self.SER_FORMAT)
        self._context = context._snapshot() if context is not None else None

    def serialize(self, obj: object) -> bytes:
        return self._encode(obj)

    def _encode(self, obj: object) -> bytes:
        if self._context is not None:
            return self._context._encode(obj)
        writer = _ValueWriter()
        writer.write(obj)
        return _pof._MARKER + bytes(writer.data)

    def deserialize(self, value: bytes) -> T:  # type: ignore
        return cast(
            T, self._context._decode(value) if self._context is not None else _ValueReader(value, framed=True).root()
        )

    def serialize_control(self, control: object, *, query: bool = False) -> bytes:
        from ._pof_controls import encode_control

        return encode_control(control, self._context, query=query)

    def _serialize_index(self, extractor: object) -> bytes:
        from .ai import BinaryQuantIndex
        from .extractor import ValueExtractor

        if not isinstance(extractor, (ValueExtractor, BinaryQuantIndex)):
            raise _pof.UnsupportedType(f"Unsupported POF index extractor {type(extractor).__name__}")
        return self.serialize_control(extractor)

    def deserialize_result(self, value: bytes) -> Any:
        from ._pof_controls import ResultReader

        # The converting v1 proxy can omit the result bytes for a null processor result.
        if value == b"":
            return None
        return ResultReader(self._context or PofContext(), value).root()

    def _encode_key(self, key: object) -> bytes:
        self._check_key(key)
        return self.serialize(key)

    def serialize_key(self, key: object) -> bytes:
        frame = self._encode_key(key)
        if self._context is not None:
            self._context._validate_key(key, frame)
        return frame

    def serialize_keys(self, keys: Iterable[object]) -> list[bytes]:
        batch = tuple(keys)
        encoded = [self._encode_key(key) for key in batch]
        if len(set(encoded)) != len(encoded):
            raise _pof.PofError("Multiple cache keys have the same POF encoding")
        if self._context is not None:
            for key, frame in zip(batch, encoded, strict=True):
                self._context._validate_key(key, frame)
        return encoded

    def deserialize_key(self, data: bytes) -> Any:
        key: object = self.deserialize(data)
        self._check_received_key(key, data, self._encode)
        return key

    @staticmethod
    def _check_received_key(key: object, data: bytes, encode: Callable[[object], bytes]) -> None:
        PofSerializer._check_key(key)
        if encode(key) != data:
            raise _pof.PofError("Received a non-reproducible POF cache key")

    @staticmethod
    def _check_key(key: object) -> None:
        # Java arrays and collections are not scalar cache keys. Compact
        # constants lose boxed type information (notably Integer vs Long).
        if key is None or isinstance(
            key,
            (
                bytes,
                list,
                dict,
                _pof.Compact,
                _pof._PrimitiveArray,
                _pof._Temporal,
                _pof.BigDecimal,
                _pof.Char,
                _pof.ObjectArray,
                _pof.SparseArray,
                _pof.UniformCollection,
                _pof.UniformMap,
            ),
        ):
            raise _pof.UnsupportedType(f"Unsupported POF cache key: {type(key).__name__}")
        if isinstance(key, _VectorValue):
            raise _pof.UnsupportedType("AI vectors and documents cannot be used as POF cache keys")
        if isinstance(key, _pof.UserType) and key.type_id < 1000:
            raise _pof.UnsupportedType("Reserved POF types cannot be used as application keys")
        try:
            hash(key)
        except TypeError as error:
            raise _pof.UnsupportedType("POF cache keys must be hashable") from error


class _FrameSerializer(Serializer):
    """Value-only adapter. Never change the parent serializer or resolve an application value."""

    def __init__(self, keys: Serializer):
        super().__init__("pof")
        self._keys = keys

    def serialize_key(self, key: object) -> bytes:
        return self._keys.serialize_key(key)

    def serialize_keys(self, keys: Iterable[object]) -> list[bytes]:
        return self._keys.serialize_keys(keys)

    def deserialize_key(self, data: bytes) -> Any:
        return self._keys.deserialize_key(data)

    def serialize(self, obj: object) -> bytes:
        if type(obj) is not PofFrame:
            raise TypeError("Encoded values must be PofFrame instances")
        return obj.data

    def deserialize(self, value: bytes) -> Any:
        return PofFrame(value)


class SerializerRegistry:
    # Keep codec state local to the session, especially the JSON pickler.
    _factories: MappingProxyType[str, Callable[[], Serializer]] = MappingProxyType(
        {JSONSerializer.SER_FORMAT: JSONSerializer, PofSerializer.SER_FORMAT: PofSerializer}
    )

    @staticmethod
    @cache
    def instance() -> SerializerRegistry:
        return SerializerRegistry()

    @property
    def serializers(self) -> MappingProxyType[str, Serializer]:
        """Return an isolated snapshot for callers inspecting the registered formats."""
        return MappingProxyType({name: factory() for name, factory in self._factories.items()})

    @staticmethod
    def serializer(ser_format: str, pof_context: PofContext | None = None) -> Serializer:
        if pof_context is not None:
            if ser_format != PofSerializer.SER_FORMAT or not isinstance(pof_context, PofContext):
                raise ValueError("pof_context requires a PofContext and ser_format='pof'")
            return PofSerializer(pof_context)
        factory = SerializerRegistry._factories.get(ser_format)
        if factory is None:
            raise ValueError("No serializer registered for format: " + ser_format)
        return factory()


class JavaProxyPickler(jsonpickle.Pickler):
    MAX_NUMERIC: Final[int] = (2**63) - 1
    MIN_NUMERIC: Final[int] = (-(2**63)) - 1

    def __init__(self, bindings: _JsonBindings | None = None, *, evolution: bool = True) -> None:
        super().__init__(make_refs=False)
        self._bindings = bindings or _JsonBindings()
        self._evolution = evolution
        self._evolution_active: set[int] = set()

    def _flatten(self, obj: Any) -> Any:
        if isinstance(obj, JsonEvolvable):
            if not self._evolution:
                raise TypeError("JsonEvolvable is a value model, not a cache key")
            binding = self._bindings.evolution.get(type(obj))
            if binding is None:
                raise TypeError("Register JsonEvolvable with proxy before creating the serializer")
            if id(obj) in self._evolution_active:
                raise ValueError("Cyclic JSON evolution value")
            self._evolution_active.add(id(obj))
            try:
                return _json_evolution.flatten(obj, binding, self._flatten)
            finally:
                self._evolution_active.remove(id(obj))
        if isinstance(obj, GraphRecord):
            raise TypeError("Use pof.encode_graph and a POF cache")
        if isinstance(obj, PofFrame):
            raise TypeError("PofFrame requires a POF cache and encoded()")
        if isinstance(obj, int):
            if obj > self.MAX_NUMERIC or obj < self.MIN_NUMERIC:
                return {_META_CLASS: _BIG_INT_ALIAS, "value": str(obj)}

        if isinstance(obj, set):
            return super()._flatten(list(obj))

        return super()._flatten(obj)

    def _getstate(self, obj: Any, data: Any) -> Any:
        state = self._flatten(obj)

        if state is not None:
            data.update(state)

        return data

    def _bulk_control(self, obj: Any) -> Any:
        # Flatten targets as keys before jsonpickle can coerce dict keys to strings.
        # Use the same registration snapshot with separate encoder state, including
        # when the processor is inside a conditional or composite.
        from .filter import InKeySetFilter

        codec = JSONSerializer(_bindings=self._bindings)
        control = copy(obj)
        if isinstance(obj, InKeySetFilter):
            control.keys = []
            result = self._flatten_fields(control)
            result["keys"] = [json.loads(f[1:]) for f in codec.serialize_keys(obj.keys)]
        else:
            control.entries = {}
            result = self._flatten_fields(control)
            entries = list(obj.entries.items())
            frames = codec.serialize_keys(k for k, _ in entries)
            result["entries"] = {
                "entries": [
                    {"key": json.loads(frame[1:]), "value": self._flatten(v)}
                    for frame, (_, v) in zip(frames, entries, strict=True)
                ]
            }
        return result

    def _flatten_obj(self, obj: Any) -> dict[str, str | dict[str, list[dict[str, Any]]]] | None:
        from .aggregator import (
            AbstractComparableAggregator,
            GroupAggregator,
            TopAggregator,
            _PofNumericAggregator,
            _PrimitiveNumericAggregator,
            _validate_group_label,
        )
        from .comparator import _validate_value_comparator
        from .extractor import ComparisonValueExtractor, MultiExtractor, PofExtractor, PofUpdater
        from .filter import InKeySetFilter, KeyAssociatedFilter, SemiLiteEventFilter
        from .processor import ConditionalPutAll, VersionedPutAll

        if isinstance(obj, ComparisonValueExtractor):
            obj._validate()
        if isinstance(obj, GroupAggregator):
            label = getattr(obj, "extractor", None)
            if isinstance(label, MultiExtractor):
                _validate_group_label(label)
        if isinstance(obj, (AbstractComparableAggregator, TopAggregator)) and obj.comparator is not None:
            _validate_value_comparator(obj.comparator)
        if isinstance(obj, SemiLiteEventFilter):
            raise TypeError("Semi-lite events require a POF session")

        if isinstance(obj, KeyAssociatedFilter):
            kind = type(obj.host_key)
            if kind not in (str, int, bool, float) and kind not in self._bindings.aliases:
                raise TypeError("Expected a JSON scalar or registered key for KeyAssociatedFilter")
        if isinstance(obj, (PofExtractor, PofUpdater)) or (
            isinstance(obj, _PofNumericAggregator) and not isinstance(obj, _PrimitiveNumericAggregator)
        ):
            raise TypeError(f"{type(obj).__name__} requires a POF session")
        if isinstance(obj, (ConditionalPutAll, VersionedPutAll, InKeySetFilter)):
            return self._bulk_control(obj)
        return self._flatten_fields(obj)

    def _flatten_fields(self, obj: Any) -> Any:
        from .processor import ConditionalPut

        result = super()._flatten_obj(obj)
        object_type = type(obj)
        alias = self._bindings.aliases.get(object_type)
        if alias is not None:
            marker = result.get(_JSON_PICKLE_OBJ, None)
            if marker is not None:
                actual: dict[str, Any] = {}
                actual[_META_CLASS] = alias
                fields = self._bindings.fields.get(object_type)
                for key, value in result.items():
                    # ignore jsonpickle specific content as well as protected keys
                    if key == _JSON_PICKLE_OBJ or str(key).startswith("_"):
                        continue

                    # store the original key/value pair as logic below may change them
                    key_ = fields.get(key, key) if fields else key
                    value_ = value

                    # if the value being serialized is a dict, serialize it as a list of key/value pairs
                    if (
                        isinstance(value_, dict)
                        # A proposed JSON record is evaluated by its named fields.
                        # Ordinary embedded dictionaries keep their Java Map encoding.
                        and not (key == "value" and isinstance(obj, ConditionalPut) and obj._view_record)
                        and _META_CLASS not in value_
                        and _META_VERSION not in value_
                        and _META_ENUM not in value_
                    ):
                        entries = []
                        for key_inner, value_inner in value.items():
                            entries.append({_JSON_KEY: key_inner, _JSON_VALUE: value_inner})

                        padding: dict[str, Any] = {}
                        padding["entries"] = entries
                        value_ = padding

                    actual[key_] = value_

                result = actual

        return result


@jsonpickle.handlers.register(Decimal)
class DecimalHandler(jsonpickle.handlers.BaseHandler):
    def flatten(self, obj: object, data: dict[str, Any]) -> dict[str, Any]:
        return {_META_CLASS: _BIG_DEC_ALIAS, _JSON_VALUE: str(obj)}

    def restore(self, obj: dict[str, Any]) -> Decimal:
        return Decimal(obj[_JSON_VALUE])


@jsonpickle.handlers.register(int)
class LargeIntHandler(jsonpickle.handlers.BaseHandler):
    def flatten(self, obj: object, data: dict[str, Any]) -> dict[str, Any]:
        return {_META_CLASS: _BIG_INT_ALIAS, _JSON_VALUE: str(obj)}

    def restore(self, obj: dict[str, Any]) -> int:
        return int(obj[_JSON_VALUE])


class JavaProxyUnpickler(jsonpickle.Unpickler):
    def __init__(
        self, *args: Any, bindings: _JsonBindings | None = None, evolution: bool = True, **kwargs: Any
    ) -> None:
        super().__init__(*args, **kwargs)
        self._bindings = bindings or _JsonBindings()
        self._evolution = evolution

    # noinspection PyUnresolvedReferences
    def _restore(self, obj: Any) -> Any:
        if isinstance(obj, _json_evolution._Input):
            if not self._evolution:
                raise TypeError("JsonEvolvable is a value model, not a cache key")
            return _json_evolution.restore(
                obj,
                lambda text: self.restore(
                    _json_evolution.prepare(text, self._bindings.evolution_aliases, self._bindings.types), reset=False
                ),
            )
        if isinstance(obj, dict):
            metadata: Any = obj.get(_META_CLASS, None)
            if metadata is not None:
                type_ = self._bindings.types.get(metadata)
                actual: dict[Any, Any] = {}
                if type_ is None:
                    if "map" in metadata.lower():
                        for entry in obj[_JSON_ENTRIES]:
                            actual[entry[_JSON_KEY]] = entry[_JSON_VALUE]
                    else:
                        return obj
                else:
                    type_name = jsonpickle.util.importable_name(type_)
                    actual[_JSON_PICKLE_OBJ] = type_name
                    rev_map = self._bindings.reverse_fields.get(type_)
                    for key, value in obj.items():
                        if key == _META_CLASS:
                            continue

                        key_ = rev_map.get(key, None) if rev_map is not None else None
                        actual[key_ if key_ is not None else key] = value

                return super().restore(actual, reset=False, classes=type_)

            # When "@Ordered" set to true which converts to OrderedDict()
            metadata = obj.get(_META_ORDERED, False)
            if metadata is True:
                o = collections.OrderedDict()
                entries = obj.get(_JSON_ENTRIES, None)
                if entries is not None:
                    for entry in obj[_JSON_ENTRIES]:
                        o[entry[_JSON_KEY]] = entry[_JSON_VALUE]
                return o

            #  When there is no "@Ordered" set. Only "entries" list exists
            if len(obj) == 1:
                entries = obj.get(_JSON_ENTRIES, None)
                if entries is not None:
                    actual = {}
                    for entry in obj[_JSON_ENTRIES]:
                        actual[entry[_JSON_KEY]] = entry[_JSON_VALUE]
                    return super().restore(actual, reset=False)

        return super()._restore(obj)


def _register(handled_type: Type[Any], alias: str) -> None:
    """
    Registers the specified type and alias.

    :param handled_type: the type
    :param alias: the alias for the type
    """
    with _registration_lock:
        _type_to_alias[handled_type] = alias
        _alias_to_type[alias] = handled_type


def _deregister(handled_type: Type[Any], alias: str) -> None:
    """
    De-registers the specified type and alias.

    :param handled_type: the type
    :param alias: the alias for the type
    """
    with _registration_lock:
        del _type_to_alias[handled_type]
        del _alias_to_type[alias]


def mappings(attributes: Dict[str, str]) -> Callable[[Type[Any]], Type[Any]]:
    """Register Python attribute names and their wire names for future JSON serializers."""

    # noinspection PyUnresolvedReferences
    def _do_register(type_: Type[Any]) -> Type[Any]:
        fields = MappingProxyType(attributes.copy())
        reverse = MappingProxyType({wire: name for name, wire in fields.items()})
        with _registration_lock:
            _attribute_mappings[type_] = fields
            _attribute_mappings_rev[type_] = reverse

        return type_

    return _do_register


def proxy(alias: str) -> Callable[[Type[Any]], Type[Any]]:
    """A class-level decorator to mark a particular type as having a Java equivalent type known
    to Coherence.  Register the alias before creating the session or JSON serializer.
    """

    def _do_register(type_: Type[Any]) -> Type[Any]:
        """
        Registers the type and its alias with the JSON serializer.  This information
        will be used when serializing/deserializing these types.

        :param type_: the Python type that has a corresponding Java type known to Coherence by the provided alias
        :return: `proxy_cls` as it was passed
        """
        _register(type_, alias)

        return type_

    return _do_register


_register(Decimal, _BIG_DEC_ALIAS)
_register(int, _BIG_INT_ALIAS)
