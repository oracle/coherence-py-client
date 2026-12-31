# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Public POF value types, encoded frames and explicit portable class bindings."""

from __future__ import annotations

from dataclasses import dataclass
from dataclasses import fields as dataclass_fields
from dataclasses import is_dataclass, replace
from typing import Any, Callable, Iterable, Self, Sequence, TypeVar, cast

from . import _pof, _pof_delta, _pof_graph
from ._pof import BigDecimal as BigDecimal
from ._pof import BigInteger as BigInteger
from ._pof import Binary as Binary
from ._pof import BooleanArray as BooleanArray
from ._pof import Char as Char
from ._pof import CharArray as CharArray
from ._pof import Compact as Compact
from ._pof import Date as Date
from ._pof import DayTimeInterval as DayTimeInterval
from ._pof import Float32 as Float32
from ._pof import Float32Array as Float32Array
from ._pof import Float64 as Float64
from ._pof import Float64Array as Float64Array
from ._pof import Int16 as Int16
from ._pof import Int16Array as Int16Array
from ._pof import Int32 as Int32
from ._pof import Int32Array as Int32Array
from ._pof import Int64 as Int64
from ._pof import Int64Array as Int64Array
from ._pof import ObjectArray as ObjectArray
from ._pof import Octet as Octet
from ._pof import PofError as PofError
from ._pof import SparseArray as SparseArray
from ._pof import Time as Time
from ._pof import TimeInterval as TimeInterval
from ._pof import Timestamp as Timestamp
from ._pof import UniformCollection as UniformCollection
from ._pof import UniformMap as UniformMap
from ._pof import UnsupportedType as UnsupportedType
from ._pof import UserType as UserType
from ._pof import YearMonthInterval as YearMonthInterval
from ._pof_graph import GraphRecord as GraphRecord

UniformDecimal = _pof.UniformDecimal
UniformRecord = _pof.UniformRecord
ZoneOffset = _pof.ZoneOffset

T = TypeVar("T")
_Schema = tuple[tuple[int, type[Any], bool], ...]
_NATIVE = (
    type(None),
    bool,
    str,
    bytes,
    list,
    dict,
    Int16,
    Int32,
    Int64,
    Float32,
    Float64,
    Octet,
    Binary,
    Int32Array,
    BigDecimal,
    Char,
    ObjectArray,
    SparseArray,
    UniformCollection,
    UniformMap,
    BigInteger,
    BooleanArray,
    CharArray,
    Int16Array,
    Int64Array,
    Float32Array,
    Float64Array,
    Date,
    Time,
    Timestamp,
    YearMonthInterval,
    TimeInterval,
    DayTimeInterval,
    Compact,
)


def _number(name: str, value: int, minimum: int = 0, maximum: int = 0x7FFFFFFF) -> None:
    if type(value) is not int or not minimum <= value <= maximum:
        raise PofError(f"{name} must be an integer in [{minimum}, {maximum}]")


@dataclass(frozen=True)
class _Registration:
    type_id: int
    cls: type[Any]
    version: int
    versionable: bool


@dataclass(frozen=True)
class _Classic(_Registration):
    read: Callable[[PofReader], Any]
    write: Callable[[PofWriter, Any], None]


@dataclass(frozen=True, slots=True)
class PortableField:
    """One Java portable property. Use boxed=True for writeObject/readObject."""

    index: int
    name: str
    kind: type
    boxed: bool = False

    def __post_init__(self) -> None:
        _number("Property index", self.index, maximum=_pof._MAX_INDEX)
        if not isinstance(self.name, str) or not self.name.isidentifier() or hasattr(Evolvable, self.name):
            raise PofError("Invalid portable field name")
        if not isinstance(self.kind, type) or type(self.boxed) is not bool:
            raise PofError("Expected a property class and a boolean boxed option")
        if not self.boxed and self.kind not in (str, bool, Int32, Int64):
            raise UnsupportedType("Expected str, bool, Int32 or Int64 for an unboxed portable field")

    def _read(self, reader: PofReader) -> Any:
        if self.boxed:
            return reader.read_object(self.index, self.kind)
        if self.kind is str:
            return reader.read_string(self.index)
        if self.kind is bool:
            return reader.read_boolean(self.index)
        if self.kind is Int32:
            return reader.read_int32(self.index)
        return reader.read_int64(self.index)

    def _write(self, writer: PofWriter, value: Any) -> None:
        if self.boxed:
            writer.write_object(self.index, value, self.kind)
        elif self.kind is str:
            writer.write_string(self.index, value)
        elif self.kind is bool:
            writer.write_boolean(self.index, value)
        elif self.kind is Int32:
            writer.write_int32(self.index, value)
        else:
            writer.write_int64(self.index, value)


@dataclass(frozen=True)
class _Level:
    type_id: int
    version: int
    fields: tuple[PortableField, ...]


@dataclass(frozen=True)
class _Portable(_Registration):
    levels: tuple[_Level, ...]


@dataclass(frozen=True)
class _LevelState:
    type_id: int
    version: int
    remainder: bytes


@dataclass(frozen=True)
class _State:
    registration: _Registration
    version: int
    schema: _Schema = ()
    remainder: bytes = b""
    levels: tuple[_LevelState, ...] = ()


class Evolvable:
    """Opt in to retaining the incoming version and unread properties on the instance.

    The slot is separate from declared fields, including on frozen or slotted dataclasses.
    Edit the decoded instance or use with_changes() for dataclasses.
    """

    __slots__ = ("_pof_state",)
    _pof_state: _State

    @property
    def data_version(self) -> int:
        """Version received from the wire, or zero on a newly constructed object."""
        state = getattr(self, "_pof_state", None)
        return state.version if state is not None else 0

    def data_version_for(self, type_id: int) -> int:
        """Incoming version of one portable level, or zero if it was absent."""
        state = getattr(self, "_pof_state", None)
        if state is None:
            return 0
        if state.registration.type_id == type_id:
            return state.version
        return next((level.version for level in state.levels if level.type_id == type_id), 0)

    def with_changes(self, **changes: Any) -> Self:
        """Replace dataclass fields while carrying the original wire metadata forward."""
        if not is_dataclass(self):
            raise TypeError("with_changes requires a dataclass")
        updated = replace(self, **changes)
        if hasattr(self, "_pof_state"):
            object.__setattr__(updated, "_pof_state", self._pof_state)
        return updated


@dataclass(frozen=True, slots=True, init=False, repr=False)
class PofFrame:
    """One owned, externally framed POF value for cache.encoded().

    Validate the complete supported wire structure without an application
    context. The encoded bytes are immutable and contain the 0x15 marker.
    """

    data: bytes

    def __init__(self, data: bytes | bytearray | memoryview):
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise TypeError("PofFrame requires bytes, bytearray or memoryview")
        if memoryview(data).nbytes > _pof._MAX_BYTES + len(_pof._MARKER):
            raise _pof.LimitError("POF byte limit exceeded")
        owned = bytes(data)
        if owned.startswith(_pof_graph.PREFIX):
            _pof_graph.GraphReader(owned, validate_only=True).root()
        else:
            _pof._FrameReader(owned, framed=True).root()
        object.__setattr__(self, "data", owned)

    def __bytes__(self) -> bytes:
        return self.data

    def property(self, path: int | Sequence[int]) -> PofFrame | None:
        """Read a record field, collection or array slot as an independent frame.

        Uniform slots regain their declared type. Missing fields and sparse
        holes return None. A tagged null remains a complete frame.
        """
        indexes = _pof._property_path(path)
        slot = _pof._FrameReader(self.data, framed=True).locate(indexes)
        data = slot.framed(self.data)
        return PofFrame(data) if data is not None else None

    def with_property(self, path: int | Sequence[int], replacement: PofFrame | None) -> PofFrame:
        """Replace a slot locally. Only record fields and sparse positions allow insertion or removal.

        Pass None to remove a field or leave a hole. Uniform replacements must
        carry the declared type. All parents must exist and lengths stay fixed.
        """
        if replacement is not None and not isinstance(replacement, PofFrame):
            raise TypeError("Expected a PofFrame or None")
        indexes = _pof._property_path(path)
        slot = _pof._FrameReader(self.data, framed=True).locate(indexes)
        if replacement is None:
            if not slot.indexed:
                raise PofError("Cannot remove a dense element")
            if slot.start == slot.end:
                return self
            return self._splice(slot.start, slot.end)

        # An existing index is part of the unchanged prefix.
        index = _pof._packed_bytes(indexes[-1]) if slot.start == slot.end else b""
        payload = _pof._slot_payload(_edit_data(replacement), slot.tag)
        return self._splice(slot.value, slot.end, index, payload)

    def _splice(self, start: int, end: int, *parts: bytes | memoryview) -> PofFrame:
        data = memoryview(self.data)
        total = len(data) - (end - start) + sum(map(len, parts))
        if total > _pof._MAX_BYTES + len(_pof._MARKER):
            raise _pof.LimitError("POF byte limit exceeded")
        # Validate combined depth and item budgets before returning any edit.
        return PofFrame(b"".join((data[:start], *parts, data[end:])))

    def _map_slot(self, key: PofFrame) -> tuple[_pof._MapHeader, _pof._FrameSlot | None]:
        return _pof._FrameReader(self.data, framed=True).map_slot(_edit_data(key))

    def map_value(self, key: PofFrame) -> PofFrame | None:
        """Look up an exact framed key. A missing key returns None, a mapped null returns a frame."""
        _, slot = self._map_slot(key)
        if slot is None:
            return None
        data = slot.framed(self.data)
        assert data is not None
        return PofFrame(data)

    def with_map_value(self, key: PofFrame, replacement: PofFrame) -> PofFrame:
        """Replace one existing map value, retaining its key and position."""
        _, slot = self._map_slot(key)
        if slot is None:
            raise PofError("Missing map key")
        return self._splice(slot.value, slot.end, _pof._slot_payload(_edit_data(replacement), slot.tag))

    def insert_map_value(self, key: PofFrame, value: PofFrame) -> PofFrame:
        """Append a new entry in wire order. Reject an existing key or incompatible uniform slot."""
        header, slot = self._map_slot(key)
        if slot is not None:
            raise PofError("Map key already present")
        return self._splice(
            header.count_at,
            len(self.data),
            _pof._packed_bytes(header.count + 1),
            memoryview(self.data)[header.entries_at :],
            _pof._slot_payload(key.data, header.key_tag),
            _pof._slot_payload(_edit_data(value), header.value_tag),
        )

    def without_map_key(self, key: PofFrame) -> PofFrame:
        """Remove the pair for an exact key. A missing key leaves the map unchanged."""
        header, slot = self._map_slot(key)
        if slot is None:
            return self
        return self._splice(
            header.count_at,
            slot.end,
            _pof._packed_bytes(header.count - 1),
            memoryview(self.data)[header.entries_at : slot.start],
        )

    def extract_delta(self, updated: PofFrame) -> bytes | None:
        """Describe the change to updated in Java BinaryDeltaCompressor format.

        The external marker participates. Identical frames return None.
        """
        return _pof_delta.extract(_edit_data(self), _edit_data(updated))

    def apply_delta(self, delta: bytes | bytearray | memoryview | None) -> PofFrame:
        """Apply a binary change locally to its exact original frame.

        The format carries no base identity. None denotes no change.
        Validate the entire result before returning it.
        """
        base = _edit_data(self)
        if delta is None:
            return self
        data = _pof_delta.apply(base, delta)
        if data.startswith(_pof_graph.PREFIX):
            raise UnsupportedType("Cannot reconstruct a POF identity graph")
        return PofFrame(data)


def _edit_data(frame: PofFrame) -> bytes:
    if not isinstance(frame, PofFrame):
        raise TypeError("Expected a PofFrame")
    if frame.data.startswith(_pof_graph.PREFIX):
        raise UnsupportedType("Cannot edit a POF identity graph")
    return frame.data


def encode_graph(root: GraphRecord) -> PofFrame:
    """Encode one graph for a reference-enabled Java POF context."""
    if type(root) is not GraphRecord:
        raise UnsupportedType("Expected a GraphRecord root")
    writer = _pof_graph.GraphWriter()
    writer.write(root)
    return PofFrame(_pof._MARKER + bytes(writer.data))


def decode_graph(frame: PofFrame) -> GraphRecord:
    """Decode shared records and cycles without resolving application classes."""
    if type(frame) is not PofFrame:
        raise TypeError("Expected a PofFrame")
    return cast(GraphRecord, _pof_graph.GraphReader(frame.data).root())


class _Properties:
    def __init__(self) -> None:
        self._schema: list[tuple[int, type[Any], bool]] = []
        self._last = -1

    def _claim(self, index: int, kind: type[Any], boxed: bool = False) -> None:
        _number("Property index", index, maximum=_pof._MAX_INDEX)
        if not isinstance(kind, type):
            raise PofError("Expected a property class")
        if len(self._schema) >= _pof._MAX_VALUES:
            raise _pof.LimitError("POF property limit exceeded")
        if index <= self._last:
            raise PofError("Property indexes must be strictly increasing")
        self._schema.append((index, kind, boxed))
        self._last = index


class PofReader(_Properties):
    """Read properties once in ascending index order. Missing primitives default to zero or false."""

    def __init__(self, version: int, fields: dict[int, tuple[object, int]]):
        super().__init__()
        self.version = version
        self._fields = fields

    def _field(self, index: int) -> tuple[object, int] | None:
        return self._fields.pop(index, None)

    def _read(self, index: int, kind: type[Any], default: object, boxed: bool = False) -> Any:
        self._claim(index, kind, boxed)
        field = self._field(index)
        if field is None:
            return default
        value = field[0]
        if isinstance(value, Compact) and kind is not Compact:
            value = value.value
            if not boxed and kind is Int64 and isinstance(value, Int32):
                value = Int64(value.value)
        if value is None and default is None:
            return None
        if type(value) is not kind:
            raise PofError(f"Property {index} expected {kind.__name__}, got {type(value).__name__}")
        return value

    def read_string(self, index: int) -> str | None:
        return self._read(index, str, None)

    def read_int32(self, index: int) -> int:
        return self._read(index, Int32, Int32(0)).value

    def read_int64(self, index: int) -> int:
        return self._read(index, Int64, Int64(0)).value

    def read_boolean(self, index: int) -> bool:
        return self._read(index, bool, False)

    def read_object(self, index: int, cls: type[T]) -> T | None:
        """Read an explicitly typed object, defaulting to None when absent."""
        return cast(T | None, self._read(index, cls, None, boxed=True))


class PofWriter(_Properties):
    """Write classic indexed properties using the Java POF primitive encodings."""

    def __init__(self) -> None:
        super().__init__()
        self._fields: list[tuple[int, object]] = []

    def write_string(self, index: int, value: str | None) -> None:
        self._claim(index, str)
        if value is not None and type(value) is not str:
            raise PofError(f"Expected string at property {index}")
        if not self._fields or value is not None:
            self._fields.append((index, value))

    def _integer(self, index: int, value: int, kind: type[Int32] | type[Int64]) -> None:
        self._claim(index, kind)
        if type(value) is not int:
            raise PofError(f"Expected integer at property {index}")
        # Java writes the first property explicitly. Later primitive properties
        # omit defaults and may use a compact constant with no width on the wire.
        if not self._fields or not -1 <= value <= 22:
            self._fields.append((index, kind(value)))
        elif value:
            self._fields.append((index, Compact(Int32(value))))

    def write_int32(self, index: int, value: int) -> None:
        self._integer(index, value, Int32)

    def write_int64(self, index: int, value: int) -> None:
        self._integer(index, value, Int64)

    def write_boolean(self, index: int, value: bool) -> None:
        self._claim(index, bool)
        if type(value) is not bool:
            raise PofError(f"Expected boolean at property {index}")
        if not self._fields:
            self._fields.append((index, value))
        elif value:
            self._fields.append((index, Compact(value)))

    def write_object(self, index: int, value: T | None, cls: type[T]) -> None:
        """Write a boxed or registered value without primitive default elision."""
        self._claim(index, cls, boxed=True)
        if value is not None and type(value) is not cls:
            raise PofError(f"Property {index} expected {cls.__name__}")
        self._fields.append((index, value))


class PofContext:
    """Build explicit class mappings. Each POF serializer takes its own snapshot."""

    def __init__(self) -> None:
        self._by_id: dict[int, _Registration] = {}
        self._by_class: dict[type[Any], _Registration] = {}

    def register(
        self,
        type_id: int,
        cls: type[T],
        *,
        version: int = 0,
        versionable: bool = False,
        read: Callable[[PofReader], T],
        write: Callable[[PofWriter, T], None],
    ) -> PofContext:
        """Register one exact class. IDs 0 through 999 are reserved for Coherence.

        Set versionable only if the Java class implements com.tangosol.util.Versionable.
        This application contract is independent of the POF schema version.
        """
        self._check_registration(type_id, cls, version, versionable)
        if not callable(read) or not callable(write):
            raise PofError("Expected reader and writer callbacks")
        item = _Classic(type_id, cls, version, versionable, read, write)
        self._by_id[type_id] = self._by_class[cls] = item
        return self

    def register_portable(
        self,
        type_id: int,
        cls: type[T],
        *,
        fields: Iterable[PortableField],
        version: int = 0,
        versionable: bool = False,
    ) -> PofContext:
        """Bind one PortableTypeSerializer level. Register base dataclasses first.

        Declare exactly this level's constructor fields, in increasing wire index
        order. A derived class may reuse a base index but cannot shadow its name.
        """
        self._check_registration(type_id, cls, version, versionable)
        _number("Portable level type ID", type_id, 1000, _pof._MAX_INDEX)
        if not is_dataclass(cls) or not issubclass(cls, Evolvable) or len(cls.__bases__) != 1:
            raise PofError("Expected a single-inheritance Evolvable dataclass")
        base = cls.__bases__[0]
        levels: tuple[_Level, ...] = ()
        if base is not Evolvable:
            parent = self._by_class.get(base)
            if not isinstance(parent, _Portable):
                raise PofError("Register the portable base class first")
            levels = parent.levels
        members = {f.name: f for f in dataclass_fields(cls) if f.init}
        if levels and any(members.get(f.name) is not f for f in dataclass_fields(base) if f.init):
            raise PofError("A portable class cannot shadow inherited fields")
        names = {f.name for level in levels for f in level.fields}
        declared = tuple(fields)
        last = -1
        for field in declared:
            if type(field) is not PortableField or field.index <= last or field.name in names:
                raise PofError("Expected increasing portable field indexes and unique names")
            if field.boxed and field.kind not in _NATIVE and field.kind not in self._by_class:
                raise UnsupportedType("Register the boxed field type first")
            names.add(field.name)
            last = field.index
        if names != members.keys():
            raise PofError("Portable fields must match the dataclass constructor fields")
        item = _Portable(type_id, cls, version, versionable, (*levels, _Level(type_id, version, declared)))
        self._by_id[type_id] = self._by_class[cls] = item
        return self

    def _check_registration(self, type_id: int, cls: type, version: int, versionable: bool) -> None:
        if type(versionable) is not bool:
            raise PofError("Expected a boolean versionable option")
        _number("Application type ID", type_id, 1000)
        _number("Implementation version", version)
        if (
            not isinstance(cls, type)
            or issubclass(cls, (PofFrame, GraphRecord, _VectorValue))
            or cls.__module__ in ("builtins", _pof.__name__)
        ):
            raise PofError("Expected an application class")
        if type_id in self._by_id or cls in self._by_class:
            raise PofError(f"Duplicate POF type ID or class: {type_id}, {cls.__name__}")

    def _snapshot(self) -> PofContext:
        context = PofContext()
        context._by_id = self._by_id.copy()
        context._by_class = self._by_class.copy()
        return context

    def _encode(self, value: object) -> bytes:
        writer = _ObjectWriter(self)
        writer.write(value)
        return _pof._MARKER + bytes(writer.data)

    def _decode(self, data: bytes) -> object:
        return _ObjectReader(self, data).root()

    def _validate_key(self, key: object, frame: bytes) -> None:
        """Check application bindings against the bytes about to be sent."""
        if type(key) not in self._by_class:
            return
        decoded = self._decode(frame)
        # Equality detects omitted identity fields. A distinct encoding can
        # also compare equal in Python and still address another Java entry.
        if decoded != key or hash(decoded) != hash(key) or self._encode(decoded) != frame:
            raise PofError("Application binding produced a non-reproducible POF cache key")


class _VectorValue:
    """Built-in AI value with a fixed CE schema and no cache-key identity."""


_VECTOR_IDS = (930, 932, 935, 951)


class _ValueReader(_pof._Reader):
    def read_record(self, type_id: int, version: int, depth: int) -> object:
        record = super().read_record(type_id, version, depth)
        if type_id in _VECTOR_IDS:
            from ._pof_ai import read_value

            return read_value(cast(UserType, record))
        return record


class _ObjectReader(_ValueReader):
    def __init__(self, context: PofContext, data: bytes):
        super().__init__(data, framed=True)
        self._context = context
        self._uniform_ids = context._by_id

    def read_record(self, type_id: int, version: int, depth: int) -> object:
        if type_id in _VECTOR_IDS:
            return super().read_record(type_id, version, depth)
        item = self._context._by_id.get(type_id)
        if item is None:
            raise UnsupportedType(f"Unregistered POF type ID {type_id}")
        if isinstance(item, _Portable):
            return self._portable(item, version, depth)
        assert isinstance(item, _Classic)
        reader = _RecordReader(version, self, depth)
        result = item.read(reader)
        if type(result) is not item.cls:
            raise PofError(f"Reader for {type_id} must return {item.cls.__name__}")
        remainder = reader.finish()
        if isinstance(result, Evolvable):
            if hasattr(result, "_pof_state"):
                raise PofError("Reader must return a fresh Evolvable instance")
            state = _State(item, version, tuple(reader._schema), remainder)
            object.__setattr__(result, "_pof_state", state)
        elif remainder or version > item.version:
            raise PofError(f"{item.cls.__name__} must be Evolvable to preserve future data")
        return result

    def _portable(self, item: _Portable, version: int, depth: int) -> Evolvable:
        if version != 0:
            raise PofError("PortableTypeSerializer requires an unversioned outer record")
        levels = {level.type_id: level for level in item.levels}
        retained: dict[int, _LevelState] = {}
        values: dict[str, Any] = {}
        for index, _ in self.property_indexes():
            self.consume(depth + 1)
            if index < 1000 or self.packed() != index:
                raise PofError("Expected a nested portable record with its type ID as the index")
            incoming = self.packed()
            if incoming < 0:
                raise PofError("Negative portable data version")
            reader = _RecordReader(incoming, self, depth + 1)
            if index in levels:
                for field in levels[index].fields:
                    values[field.name] = field._read(reader)
            elif index in self._context._by_id:
                raise PofError("Unexpected registered type in portable hierarchy")
            retained[index] = _LevelState(index, incoming, reader.finish(portable=True))
        if item.type_id not in retained:
            raise PofError("Missing portable leaf record")
        # A class introduced after the writer's schema has no stream of its own.
        for level in item.levels:
            if level.type_id not in retained:
                defaults = PofReader(0, {})
                for field in level.fields:
                    values[field.name] = field._read(defaults)
        result = item.cls(**values)
        if type(result) is not item.cls or hasattr(result, "_pof_state"):
            raise PofError("Expected a fresh portable instance")
        state = _State(item, retained[item.type_id].version, levels=tuple(retained.values()))
        object.__setattr__(result, "_pof_state", state)
        return cast(Evolvable, result)


class _RecordReader(PofReader):
    """Decode only the properties selected by the registered reader."""

    def __init__(self, version: int, source: _ObjectReader, depth: int):
        super().__init__(version, {})
        self._source = source
        self._depth = depth
        self._indexes = source.property_indexes()
        self._current = next(self._indexes, None)

    def _field(self, index: int) -> tuple[object, int] | None:
        if self._current is None or self._current[0] > index:
            return None
        current, start = self._current
        if current < index:
            raise PofError(f"Reader skipped property {current} before a known property")
        value = self._source.read(self._depth + 1)
        nested = self._source._context._by_class.get(type(value))
        if nested is not None and index == nested.type_id:
            raise UnsupportedType("Use register_portable for nested Java @PortableType layouts")
        self._current = next(self._indexes, None)
        return value, start

    def finish(self, *, portable: bool = False) -> bytes:
        if self._current is None:
            return b""
        first, start = self._current
        if first <= self._last:
            raise PofError(f"Reader skipped property {first} before a known property")
        # Scan the unread suffix with the same structural rules as PofFrame.
        # It shares the enclosing record's budget and ends at its own terminator.
        source = self._source
        tail = _pof._FrameReader(source.data, framed=source.framed)
        tail.pos, tail.remaining = start, source.remaining
        for index, value, _ in tail.properties(self._depth):
            if not portable and isinstance(value, UserType) and index == value.type_id:
                raise UnsupportedType("Use register_portable for nested Java @PortableType layouts")
        source.pos, source.remaining = tail.pos, tail.remaining
        self._current = None
        return source.data[start : source.pos]


class _ValueWriter(_pof._Writer):
    def write(self, value: object, depth: int = 0) -> None:
        if isinstance(value, _VectorValue):
            from ._pof_ai import value_record

            value = value_record(value)
        super().write(value, depth)


class _ObjectWriter(_ValueWriter):
    def __init__(self, context: PofContext):
        super().__init__()
        self._context = context
        self._uniform_ids = context._by_id

    def write(self, value: object, depth: int = 0) -> None:
        item = self._context._by_class.get(type(value))
        if item is None:
            if isinstance(value, UserType):
                raise UnsupportedType("Raw records cannot bypass POF class registration")
            if type(value) not in _NATIVE and not isinstance(value, (_VectorValue, _pof._RawArray)):
                raise UnsupportedType(f"Unregistered POF class {type(value).__name__}")
            super().write(value, depth)
            return
        self.consume(depth)
        self.packed(item.type_id)
        self._record_body(item, value, depth)

    def _uniform_record(self, item: object, type_id: int, depth: int) -> None:
        registration = self._context._by_id[type_id]
        if type(item) is not registration.cls:
            raise PofError(f"Expected uniform POF type {type_id} ({registration.cls.__name__})")
        self.consume(depth)
        self._record_body(registration, item, depth)

    def _record_body(self, item: _Registration, value: object, depth: int) -> None:
        state: _State | None = getattr(value, "_pof_state", None) if isinstance(value, Evolvable) else None
        if state is not None and state.registration is not item:
            raise PofError("Cannot move an evolvable object to a different registration")
        if isinstance(item, _Portable):
            self._portable(item, value, state, depth)
            return
        assert isinstance(item, _Classic)
        writer = PofWriter()
        item.write(writer, value)
        if state is not None and tuple(writer._schema) != state.schema:
            raise PofError("Writing different property indexes or types would lose data")
        self.packed(max(item.version, state.version) if state else item.version)
        self._properties(writer, state.remainder if state else b"", depth)

    def _portable(self, item: _Portable, value: object, state: _State | None, depth: int) -> None:
        levels = {level.type_id: level for level in item.levels}
        retained = {level.type_id: level for level in state.levels} if state else {}
        self.packed(0)
        for type_id in sorted(levels.keys() | retained.keys()):
            self.consume(depth + 1)
            self.packed(type_id)  # property index
            self.packed(type_id)  # nested record
            incoming = retained.get(type_id)
            version = incoming.version if incoming else 0
            writer = PofWriter()
            if type_id in levels:
                level = levels[type_id]
                version = max(version, level.version)
                for field in level.fields:
                    field._write(writer, getattr(value, field.name))
            elif type_id in self._context._by_id:
                raise PofError("Unexpected registered type in portable hierarchy")
            self.packed(version)
            self._properties(writer, incoming.remainder if incoming else b"", depth + 1)
        self.packed(-1)

    def _properties(self, writer: PofWriter, remainder: bytes, depth: int) -> None:
        for index, field in writer._fields:
            nested = self._context._by_class.get(type(field))
            if nested is not None and index == nested.type_id:
                raise UnsupportedType("Use register_portable for nested Java @PortableType layouts")
            self.packed(index)
            self.write(field, depth + 1)
        if not remainder:
            self.packed(-1)
        else:
            # The retained bytes include the terminator. Charge the original
            # properties against the new parent depth and remaining value budget.
            tail = _pof._FrameReader(remainder, framed=False)
            tail.remaining = self.remaining
            for index, _, _ in tail.properties(depth):
                if index <= writer._last:
                    raise PofError("Cannot overwrite retained properties")
            if tail.pos != len(remainder):
                raise PofError("Trailing data after retained properties")
            self.remaining = tail.remaining
            self.append(remainder)
