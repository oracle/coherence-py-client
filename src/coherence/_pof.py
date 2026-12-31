# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Internal POF wire values. No class loading, object registration or transport dependencies.

Java numbers have explicit widths, including inside maps. Bare Python int and float
are ambiguous. Float32 rounds to IEEE binary32, Float64 uses binary64. Object
references are outside the typed value subset. User types are
inert indexed records. The caller must select POF before invoking the framed codec.
"""

from __future__ import annotations

import calendar
import math
import struct
from dataclasses import dataclass, field
from decimal import Decimal
from typing import ClassVar, Container, Iterable, Iterator, Literal, Self, Sequence

_MARKER = b"\x15"
_MAX_INDEX = 0x7FFFFFFE  # Java reserves Integer.MAX_VALUE for the end of a record.
_MAX_BYTES = 16 * 1024 * 1024
_MAX_VALUES = 100_000
_MAX_DEPTH = 64

# com.tangosol.io.pof.PofConstants
_INT16, _INT32, _INT64, _INT128 = -1, -2, -3, -4
_FLOAT32, _FLOAT64, _FLOAT128 = -5, -6, -7
_DECIMALS = {-8: (32, 7, 96), -9: (64, 16, 384), -10: (128, 34, 6144)}  # bits, precision, maximum scale
_BOOLEAN, _OCTET, _BINARY, _CHAR, _STRING = -11, -12, -13, -14, -15
_DATE, _YEAR_MONTH_INTERVAL, _TIME, _TIME_INTERVAL, _DATETIME, _DAY_TIME_INTERVAL = -16, -17, -18, -19, -20, -21
_COLLECTION, _UNIFORM_COLLECTION, _ARRAY, _UNIFORM_ARRAY = -22, -23, -24, -25
_SPARSE_ARRAY, _UNIFORM_SPARSE_ARRAY = -26, -27
_MAP, _UNIFORM_KEYS_MAP, _UNIFORM_MAP = -28, -29, -30
_FALSE, _TRUE, _EMPTY_STRING, _EMPTY_COLLECTION, _NULL = -33, -34, -35, -36, -37
_POS_INFINITY, _NEG_INFINITY, _NAN = -38, -39, -40
_MINUS_ONE, _ZERO, _TWENTY_TWO = -41, -42, -64


class PofError(ValueError):
    """Malformed or out-of-range POF value."""


class FramingError(PofError):
    """Invalid external serializer framing."""


class TruncatedError(PofError):
    """Incomplete POF root or field."""


class LimitError(PofError):
    """Exceeded the byte, nesting or value budget."""


class UnsupportedType(PofError):
    """A wire or Python type outside the supported subset."""


@dataclass(frozen=True, slots=True)
class Int16:
    value: int


@dataclass(frozen=True, slots=True)
class Int32:
    value: int


@dataclass(frozen=True, slots=True)
class Int64:
    value: int


@dataclass(frozen=True, slots=True)
class BigInteger:
    """Java BigInteger represented by a signed, packed POF int128."""

    value: int


@dataclass(frozen=True, slots=True)
class Char:
    """One BMP Unicode scalar, distinct from a Java String."""

    value: str

    def __post_init__(self) -> None:
        if (
            type(self.value) is not str
            or len(self.value) != 1
            or ord(self.value) > 0xFFFF
            or 0xD800 <= ord(self.value) <= 0xDFFF
        ):
            raise PofError("Expected a single BMP Unicode scalar")


@dataclass(frozen=True, slots=True)
class BigDecimal:
    """Java BigDecimal. Use the smallest fitting POF width unless specified."""

    unscaled: int
    scale: int
    bits: int | None = None

    def __post_init__(self) -> None:
        if type(self.unscaled) is not int or type(self.scale) is not int:
            raise PofError("Expected integer POF decimal components")
        if self.bits is not None and type(self.bits) is not int:
            raise PofError("Invalid POF decimal width")
        for bits, precision, maximum in _DECIMALS.values():
            if self.bits is not None and self.bits != bits:
                continue
            if abs(self.unscaled) < 10**precision and 1 - maximum <= self.scale <= maximum:
                object.__setattr__(self, "bits", bits)
                return
        raise PofError("Invalid POF decimal width, precision or scale")

    @property
    def value(self) -> Decimal:
        """Exact value, independent of the caller's decimal context."""
        return Decimal((int(self.unscaled < 0), tuple(map(int, str(abs(self.unscaled)))), -self.scale))

    @classmethod
    def from_decimal(cls, value: Decimal) -> Self:
        """Preserve scale. Java BigDecimal cannot distinguish negative zero."""
        if not isinstance(value, Decimal) or not value.is_finite():
            raise PofError("Expected a finite decimal")
        sign, digits, exponent = value.as_tuple()
        if len(digits) > 34:
            raise PofError("Invalid POF decimal precision")
        coefficient = int("".join(map(str, digits)))
        return cls(-coefficient if sign else coefficient, -int(exponent))


@dataclass(frozen=True, slots=True)
class UniformDecimal:
    """Fixed POF decimal width shared by every BigDecimal in a uniform slot."""

    bits: int

    def __post_init__(self) -> None:
        if type(self.bits) is not int or self.bits not in (32, 64, 128):
            raise PofError("Expected decimal width 32, 64 or 128")


@dataclass(frozen=True, slots=True)
class UniformRecord:
    """A uniform application record declaration. Typed access requires a PofContext binding."""

    type_id: int

    def __post_init__(self) -> None:
        if type(self.type_id) is not int or not 1000 <= self.type_id < 2**31:
            raise UnsupportedType("Expected a POF application type ID from 1000 to 2147483647")


_ElementType = type | UniformDecimal | UniformRecord


@dataclass(frozen=True, slots=True)
class ObjectArray:
    """Java Object[]. An optional element type selects uniform object encoding."""

    values: tuple[object, ...]
    element_type: _ElementType | None = None

    def __post_init__(self) -> None:
        if (
            self.element_type is not None
            and self.element_type not in _OBJECT_ELEMENTS
            and not isinstance(self.element_type, (UniformDecimal, UniformRecord))
        ):
            raise UnsupportedType("Use a primitive array for primitive element types")
        if type(self.values) is not tuple:
            raise PofError("Expected a tuple of array elements")
        if len(self.values) > _MAX_VALUES:
            raise LimitError("POF value limit exceeded")


@dataclass(frozen=True, slots=True)
class SparseArray:
    """A Java LongArray with holes distinct from explicit nulls."""

    length: int
    entries: tuple[tuple[int, object], ...]
    element_type: _ElementType | None = None

    def __post_init__(self) -> None:
        if type(self.length) is not int or self.length < 0 or type(self.entries) is not tuple:
            raise PofError("Invalid POF sparse array")
        if self.element_type is not None:
            _element_tag(self.element_type)
        if self.length > _MAX_VALUES:
            raise LimitError("POF value limit exceeded")
        previous = -1
        for entry in self.entries:
            if type(entry) is not tuple or len(entry) != 2:
                raise PofError("Expected sparse array index and value pairs")
            index = entry[0]
            if type(index) is not int or not previous < index < self.length:
                raise PofError("Invalid sparse array index")
            previous = index


@dataclass(frozen=True, slots=True)
class _Float:
    # Java boxed floats compare at their declared precision, distinguish the
    # signs of zero and treat NaN as equal to NaN. Use the same identity in maps.
    _format: ClassVar[str]
    value: float = field(compare=False)
    _wire: bytes = field(init=False, repr=False)

    def __post_init__(self) -> None:
        if type(self.value) is not float:
            raise PofError("Expected a floating-point value")
        try:
            wire = struct.pack(self._format, math.nan if math.isnan(self.value) else self.value)
        except OverflowError as error:
            raise PofError("Float out of range") from error
        object.__setattr__(self, "_wire", wire)
        object.__setattr__(self, "value", struct.unpack(self._format, wire)[0])


class Float32(_Float):
    __slots__ = ()
    _format = ">f"


class Float64(_Float):
    __slots__ = ()
    _format = ">d"


@dataclass(frozen=True, slots=True)
class Octet:
    value: int


@dataclass(frozen=True, slots=True)
class Binary:
    """Java Binary. Plain Python bytes represent a Java byte array."""

    value: bytes


# Intrinsics with a single tag and an unambiguous payload. Keep type
# declarations even when the container is empty.
_SCALARS: dict[type, int] = {
    Int16: _INT16,
    Int32: _INT32,
    Int64: _INT64,
    BigInteger: _INT128,
    Float32: _FLOAT32,
    Float64: _FLOAT64,
    bool: _BOOLEAN,
    Octet: _OCTET,
    Binary: _BINARY,
    Char: _CHAR,
    str: _STRING,
}
_SCALAR_CLASSES = tuple(_SCALARS)
_ELEMENT_TYPES = {tag: kind for kind, tag in _SCALARS.items()}
_OBJECT_ELEMENTS = (str, Binary, BigInteger)


def _decimal_tag(bits: int | None) -> int:
    return next(tag for tag, (width, _, _) in _DECIMALS.items() if width == bits)


def _element_tag(kind: _ElementType) -> int:
    if isinstance(kind, UniformRecord):
        return kind.type_id
    if isinstance(kind, UniformDecimal):
        return _decimal_tag(kind.bits)
    if type(kind) is not type or kind not in _SCALARS:
        raise UnsupportedType("Unsupported uniform POF element type")
    return _SCALARS[kind]


@dataclass(frozen=True, slots=True)
class UniformCollection:
    """POF collection with one shared type and no null elements."""

    element_type: _ElementType
    values: tuple[object, ...]

    def __post_init__(self) -> None:
        _element_tag(self.element_type)
        if type(self.values) is not tuple:
            raise PofError("Expected a tuple of collection elements")
        if len(self.values) > _MAX_VALUES:
            raise LimitError("POF value limit exceeded")


@dataclass(frozen=True, slots=True)
class UniformMap:
    """Ordered pairs with a shared key type and optionally a shared value type."""

    key_type: _ElementType
    entries: tuple[tuple[object, object], ...]
    value_type: _ElementType | None = None

    def __post_init__(self) -> None:
        _element_tag(self.key_type)
        if self.value_type is not None:
            _element_tag(self.value_type)
        if type(self.entries) is not tuple:
            raise PofError("Expected a tuple of map entries")
        if len(self.entries) * 2 > _MAX_VALUES:
            raise LimitError("POF value limit exceeded")
        seen = set()
        for entry in self.entries:
            if type(entry) is not tuple or len(entry) != 2:
                raise PofError("Expected map key and value pairs")
            # Application keys need the active binding. Check duplicates by
            # encoded bytes at the codec boundary, never by record equality.
            if isinstance(self.key_type, UniformRecord):
                continue
            if type(entry[0]) is not (BigDecimal if isinstance(self.key_type, UniformDecimal) else self.key_type):
                raise PofError("Expected pairs with the declared key type")
            if entry[0] in seen:
                raise PofError("Duplicate map key")
            seen.add(entry[0])


@dataclass(frozen=True, slots=True)
class _RawArray:
    """Java raw primitive array. The enclosing schema supplies the element width."""

    data: bytes
    width: int


class _PrimitiveArray:
    __slots__ = ()
    _tag: ClassVar[int]

    def _check_size(self, values: tuple[object, ...]) -> None:
        if type(values) is not tuple:
            raise PofError("Expected a tuple of primitive values")
        if len(values) > _MAX_VALUES:
            raise LimitError("POF value limit exceeded")


@dataclass(frozen=True, slots=True)
class BooleanArray(_PrimitiveArray):
    _tag = _BOOLEAN
    values: tuple[bool, ...]

    def __post_init__(self) -> None:
        self._check_size(self.values)
        if any(type(value) is not bool for value in self.values):
            raise PofError("Expected boolean array elements")


@dataclass(frozen=True, slots=True)
class _IntegerArray(_PrimitiveArray):
    values: tuple[int, ...]

    def __post_init__(self) -> None:
        self._check_size(self.values)


class Int16Array(_IntegerArray):
    __slots__ = ()
    _tag = _INT16


class Int32Array(_IntegerArray):
    __slots__ = ()
    _tag = _INT32


class Int64Array(_IntegerArray):
    __slots__ = ()
    _tag = _INT64


class CharArray(_IntegerArray):
    """Java UTF-16 code units, including individual surrogate code units."""

    __slots__ = ()
    _tag = _CHAR


@dataclass(frozen=True, slots=True)
class _FloatArray(_PrimitiveArray):
    values: tuple[float, ...] = field(compare=False)
    _wire: bytes = field(init=False, repr=False)
    _format: ClassVar[str]

    def __post_init__(self) -> None:
        self._check_size(self.values)
        if any(type(value) is not float for value in self.values):
            raise PofError("Expected floating-point array elements")
        fmt = f">{len(self.values)}{self._format}"
        try:
            wire = struct.pack(fmt, *self.values)
        except OverflowError as error:
            raise PofError("Float out of range") from error
        object.__setattr__(self, "_wire", wire)
        object.__setattr__(self, "values", struct.unpack(fmt, wire))

    @classmethod
    def _from_wire(cls, count: int, wire: bytes) -> Self:
        # Preserve NaN payloads even when Python widens a signaling float to a double.
        result = object.__new__(cls)
        object.__setattr__(result, "_wire", wire)
        object.__setattr__(result, "values", struct.unpack(f">{count}{cls._format}", wire))
        return result


class Float32Array(_FloatArray):
    __slots__ = ()
    _tag = _FLOAT32
    _format = "f"


class Float64Array(_FloatArray):
    __slots__ = ()
    _tag = _FLOAT64
    _format = "d"


_INTEGER_ARRAYS = {_INT16: (Int16Array, 16), _INT32: (Int32Array, 32), _INT64: (Int64Array, 64)}


def _check_components(*parts: int) -> None:
    if any(type(n) is not int or not -(2**31) <= n < 2**31 for n in parts):
        raise PofError("Expected signed 32-bit integers for POF calendar components")


def _check_clock(hour: int, minute: int, second: int, nanos: int) -> None:
    if not (0 <= hour < 24 and 0 <= minute < 60 and 0 <= second <= 60 and 0 <= nanos < 1_000_000_000):
        raise PofError("Invalid POF time")
    if second == 60 and nanos:
        raise PofError("Fractional POF leap second")


def _check_interval(days: int, hours: int, minutes: int, seconds: int, nanos: int) -> None:
    _check_components(days, hours, minutes, seconds, nanos)
    # Java PofHelper allows a sign on the first nonzero component only.
    parts = [hours, minutes, seconds, nanos]
    if days == 0:
        for i, part in enumerate(parts):
            if part:
                parts[i] = abs(part)
                break
    _check_clock(*parts)


class _Temporal:
    """Wire calendar and interval values. No implicit conversion to a local instant."""

    __slots__ = ()


@dataclass(frozen=True, slots=True)
class Date(_Temporal):
    year: int
    month: int
    day: int

    def __post_init__(self) -> None:
        _check_components(self.year, self.month, self.day)
        if not 1 <= self.month <= 12 or not 1 <= self.day <= calendar.monthrange(self.year, self.month)[1]:
            raise PofError("Invalid POF date")


@dataclass(frozen=True, slots=True)
class ZoneOffset:
    """Signed hours and unsigned offset minutes as encoded by Java RawTime."""

    hours: int
    minutes: int = 0

    def __post_init__(self) -> None:
        _check_components(self.hours, self.minutes)
        if abs(self.hours) > 23 or not 0 <= self.minutes <= 59:
            raise PofError("Invalid POF zone offset")


@dataclass(frozen=True, slots=True)
class Time(_Temporal):
    """Wall time. An unspecified zone, UTC and an explicit zero offset are distinct."""

    hour: int
    minute: int
    second: int
    nanos: int = 0
    zone: Literal["UTC"] | ZoneOffset | None = None

    def __post_init__(self) -> None:
        _check_components(self.hour, self.minute, self.second, self.nanos)
        _check_clock(self.hour, self.minute, self.second, self.nanos)
        if self.zone is not None and type(self.zone) is not ZoneOffset and self.zone != "UTC":
            raise PofError("Invalid POF time zone")


@dataclass(frozen=True, slots=True)
class Timestamp(_Temporal):
    date: Date
    time: Time

    def __post_init__(self) -> None:
        if type(self.date) is not Date or type(self.time) is not Time:
            raise PofError("Expected POF Date and Time")


@dataclass(frozen=True, slots=True)
class YearMonthInterval(_Temporal):
    years: int
    months: int

    def __post_init__(self) -> None:
        _check_components(self.years, self.months)
        if self.years == 0 and abs(self.months) > 11:
            raise PofError("Invalid POF month interval")


@dataclass(frozen=True, slots=True)
class TimeInterval(_Temporal):
    hours: int
    minutes: int
    seconds: int
    nanos: int = 0

    def __post_init__(self) -> None:
        _check_interval(0, self.hours, self.minutes, self.seconds, self.nanos)


@dataclass(frozen=True, slots=True)
class DayTimeInterval(_Temporal):
    days: int
    hours: int
    minutes: int
    seconds: int
    nanos: int = 0

    def __post_init__(self) -> None:
        _check_interval(self.days, self.hours, self.minutes, self.seconds, self.nanos)


@dataclass(frozen=True, slots=True)
class UserType:
    type_id: int
    version: int
    properties: tuple[tuple[int, object], ...]


@dataclass(frozen=True, slots=True)
class Compact:
    """Preserve a compact primitive encoding separately from its boxed form."""

    value: object


class _Budget:
    # Typed codecs supply the context snapshot. Structural reads need no
    # bindings and can skip any application record without calling user code.
    _uniform_ids: Container[int] = ()

    def _check_uniform_id(self, type_id: int) -> None:
        if type_id not in self._uniform_ids:
            raise UnsupportedType(f"Unregistered uniform POF type ID {type_id}")

    def __init__(self) -> None:
        self.remaining = _MAX_VALUES

    def consume(self, depth: int, count: int = 1) -> None:
        if depth > _MAX_DEPTH or count > self.remaining:
            raise LimitError("POF depth or value limit exceeded")
        self.remaining -= count


def _check_record_key(seen: set[bytes], key: bytes) -> None:
    if key in seen:
        raise PofError("Duplicate uniform record map key")
    seen.add(key)


class _Writer(_Budget):
    def __init__(self) -> None:
        super().__init__()
        self.data = bytearray()

    def append(self, data: bytes) -> None:
        if len(data) > _MAX_BYTES - len(self.data):
            raise LimitError("POF byte limit exceeded")
        self.data.extend(data)

    def packed(self, value: int, bits: int = 32) -> None:
        limit = 1 << (bits - 1)
        if type(value) is not int or not -limit <= value < limit:
            raise PofError(f"Expected signed {bits}-bit integer")
        # The first group carries six bits and a complement flag, the rest seven.
        magnitude = ~value if value < 0 else value
        group = (0x40 if value < 0 else 0) | (magnitude & 0x3F)
        magnitude >>= 6
        while magnitude:
            self.data.append(group | 0x80)
            group = magnitude & 0x7F
            magnitude >>= 7
        self.data.append(group)
        if len(self.data) > _MAX_BYTES:
            raise LimitError("POF byte limit exceeded")

    def blob(self, data: bytes) -> None:
        if type(data) is not bytes:
            raise PofError("Expected bytes")
        self.packed(len(data))
        self.append(data)

    def uniform_array(self, array: BooleanArray | _IntegerArray | _FloatArray, depth: int) -> None:
        self.packed(_UNIFORM_ARRAY)
        self.packed(array._tag)
        self.consume(depth + 1, len(array.values))
        self.packed(len(array.values))
        if isinstance(array, _FloatArray):
            self.append(array._wire)
        elif isinstance(array, BooleanArray):
            self.append(bytes(array.values))
        elif isinstance(array, CharArray):
            for code in array.values:
                if type(code) is not int or not 0 <= code <= 0xFFFF:
                    raise PofError("Expected UTF-16 code unit")
                self.append(chr(code).encode("utf-8", "surrogatepass"))
        else:
            bits = _INTEGER_ARRAYS[array._tag][1]
            for number in array.values:
                self.packed(number, bits)

    def _date(self, value: Date) -> None:
        self.packed(value.year)
        self.packed(value.month)
        self.packed(value.day)

    def _clock(self, value: Time) -> None:
        self.packed(value.hour)
        self.packed(value.minute)
        self.packed(value.second)
        millis, remainder = divmod(value.nanos, 1_000_000)
        self.packed(-value.nanos if remainder else millis)
        if isinstance(value.zone, ZoneOffset):
            self.packed(2)
            self.packed(value.zone.hours)
            self.packed(value.zone.minutes)
        else:
            self.packed(1 if value.zone == "UTC" else 0)

    def _temporal(self, value: _Temporal) -> None:
        if isinstance(value, Date):
            self.packed(_DATE)
            self._date(value)
        elif isinstance(value, Time):
            self.packed(_TIME)
            self._clock(value)
        elif isinstance(value, Timestamp):
            self.packed(_DATETIME)
            self._date(value.date)
            self._clock(value.time)
        elif isinstance(value, YearMonthInterval):
            self.packed(_YEAR_MONTH_INTERVAL)
            self.packed(value.years)
            self.packed(value.months)
        elif isinstance(value, (TimeInterval, DayTimeInterval)):
            if isinstance(value, DayTimeInterval):
                self.packed(_DAY_TIME_INTERVAL)
                self.packed(value.days)
            else:
                self.packed(_TIME_INTERVAL)
            self.packed(value.hours)
            self.packed(value.minutes)
            self.packed(value.seconds)
            self.packed(value.nanos)
        else:
            raise UnsupportedType("Unsupported temporal value")

    def compact(self, value: object) -> None:
        if type(value) is bool:
            self.packed(_TRUE if value else _FALSE)
        elif isinstance(value, Int32) and type(value.value) is int and -1 <= value.value <= 22:
            self.packed(_ZERO - value.value)
        elif isinstance(value, str) and not value:
            self.packed(_EMPTY_STRING)
        elif isinstance(value, list) and not value:
            self.packed(_EMPTY_COLLECTION)
        elif isinstance(value, Float64) and not math.isfinite(value.value):
            self.packed(_NAN if math.isnan(value.value) else _POS_INFINITY if value.value > 0 else _NEG_INFINITY)
        else:
            raise UnsupportedType("No compact encoding for this value")

    def _scalar(self, value: object) -> None:
        # The caller has already written the tag or the container header.
        if type(value) is bool:
            self.packed(int(value))
        elif isinstance(value, Int16):
            self.packed(value.value, 16)
        elif isinstance(value, Int32):
            self.packed(value.value)
        elif isinstance(value, Int64):
            self.packed(value.value, 64)
        elif isinstance(value, BigInteger):
            self.packed(value.value, 128)
        elif isinstance(value, (Float32, Float64)):
            self.append(value._wire)
        elif isinstance(value, Char):
            self.append(value.value.encode("utf-8"))
        elif isinstance(value, Octet):
            if type(value.value) is not int or not 0 <= value.value <= 255:
                raise PofError("Expected unsigned octet")
            self.append(bytes([value.value]))
        elif isinstance(value, str):
            if len(value) > _MAX_BYTES - len(self.data):
                raise LimitError("POF byte limit exceeded")
            try:
                self.blob(value.encode("utf-8"))
            except UnicodeEncodeError as error:
                raise PofError("Invalid Unicode string") from error
        elif isinstance(value, Binary):
            self.blob(value.value)
        else:
            raise UnsupportedType("Unsupported scalar type")

    def _declaration(self, kind: _ElementType) -> None:
        if isinstance(kind, UniformRecord):
            self._check_uniform_id(kind.type_id)
        self.packed(_element_tag(kind))

    def _uniform_record(self, item: object, type_id: int, depth: int) -> None:
        raise UnsupportedType(f"Unregistered uniform POF type ID {type_id}")

    def _element(self, item: object, kind: _ElementType | None, depth: int) -> None:
        if kind is None:
            self.write(item, depth)
        elif isinstance(kind, UniformRecord):
            self._uniform_record(item, kind.type_id, depth)
        elif isinstance(kind, UniformDecimal):
            if type(item) is not BigDecimal or item.bits != kind.bits:
                raise PofError(f"Expected a non-null decimal{kind.bits} value")
            self.consume(depth)
            self.packed(item.unscaled, 128)
            self.packed(item.scale)
        else:
            if type(item) is not kind:
                raise PofError("Expected a non-null value of the declared uniform type")
            self.consume(depth)
            self._scalar(item)

    def write(self, value: object, depth: int = 0) -> None:
        self.consume(depth)
        if value is None:
            self.packed(_NULL)
        elif isinstance(value, _SCALAR_CLASSES):
            tag = _SCALARS.get(type(value))
            if tag is None:
                # Plain unregistered reads and writes permit scalar subclasses.
                tag = next(t for cls, t in _SCALARS.items() if isinstance(value, cls))
            self.packed(tag)
            self._scalar(value)
        elif isinstance(value, _Temporal):
            self._temporal(value)
        elif isinstance(value, BigDecimal):
            self.packed(_decimal_tag(value.bits))
            self.packed(value.unscaled, 128)
            self.packed(value.scale)
        elif isinstance(value, bytes):
            self.packed(_UNIFORM_ARRAY)
            self.packed(_OCTET)
            self.blob(value)
        elif isinstance(value, _RawArray):
            count = len(value.data) // value.width
            self.consume(depth + 1, count)
            self.packed(_UNIFORM_ARRAY)
            self.packed(_OCTET)
            self.packed(count)
            self.append(value.data)
        elif isinstance(value, (BooleanArray, _IntegerArray, _FloatArray)):
            self.uniform_array(value, depth)
        elif isinstance(value, SparseArray):
            self.packed(_SPARSE_ARRAY if value.element_type is None else _UNIFORM_SPARSE_ARRAY)
            if value.element_type is not None:
                self._declaration(value.element_type)
            self.packed(value.length)
            # Each present element is charged by write. Charge the holes here.
            self.consume(depth + 1, value.length - len(value.entries))
            for index, item in value.entries:
                self.packed(index)
                self._element(item, value.element_type, depth + 1)
            self.packed(-1)
        elif isinstance(value, (UniformCollection, ObjectArray)) and value.element_type is not None:
            self.packed(_UNIFORM_ARRAY if isinstance(value, ObjectArray) else _UNIFORM_COLLECTION)
            self._declaration(value.element_type)
            self.packed(len(value.values))
            for item in value.values:
                self._element(item, value.element_type, depth + 1)
        elif isinstance(value, UniformMap):
            self.packed(_UNIFORM_KEYS_MAP if value.value_type is None else _UNIFORM_MAP)
            self._declaration(value.key_type)
            if value.value_type is not None:
                self._declaration(value.value_type)
            self.packed(len(value.entries))
            seen: set[bytes] = set()
            for key, item in value.entries:
                start = len(self.data)
                self._element(key, value.key_type, depth + 1)
                if isinstance(value.key_type, UniformRecord):
                    _check_record_key(seen, bytes(self.data[start:]))
                self._element(item, value.value_type, depth + 1)
        elif isinstance(value, (list, ObjectArray)):
            self.packed(_ARRAY if isinstance(value, ObjectArray) else _COLLECTION)
            elements = value.values if isinstance(value, ObjectArray) else value
            self.packed(len(elements))
            for item in elements:
                self.write(item, depth + 1)
        elif isinstance(value, dict):
            self.packed(_MAP)
            self.packed(len(value))
            for key, item in value.items():
                self.write(key, depth + 1)
                self.write(item, depth + 1)
        elif isinstance(value, UserType):
            self.write_record(value.type_id, value.version, value.properties, depth)
        elif isinstance(value, Compact):
            self.compact(value.value)
        else:
            raise UnsupportedType(f"Unsupported Python type {type(value).__name__}")

    def write_record(self, type_id: int, version: int, properties: Iterable[tuple[int, object]], depth: int) -> None:
        if type_id < 0 or version < 0:
            raise PofError("Negative type ID or version")
        self.packed(type_id)
        self.packed(version)
        previous = -1
        for index, item in properties:
            if type(index) is not int or index > _MAX_INDEX or index <= previous:
                raise PofError("Property indexes must be nonnegative and strictly increasing")
            self.packed(index)
            self.write(item, depth + 1)
            previous = index
        self.packed(-1)


class _Reader(_Budget):
    def __init__(self, data: bytes, *, framed: bool) -> None:
        super().__init__()
        if not isinstance(data, bytes):
            raise PofError("Expected immutable bytes")
        if framed and not data.startswith(_MARKER):
            raise FramingError("Missing external serializer marker")
        self.framed = framed
        self.pos = len(_MARKER) if framed else 0
        if len(data) - self.pos > _MAX_BYTES:
            raise LimitError("POF byte limit exceeded")
        self.data = data

    def root(self) -> object:
        result = self.read()
        if self.pos != len(self.data):
            raise PofError("Trailing data after POF root")
        return result

    def take(self, size: int) -> bytes:
        if size < 0:
            raise PofError("Negative length")
        if size > _MAX_BYTES:
            raise LimitError("POF byte limit exceeded")
        end = self.pos + size
        if end > len(self.data):
            raise TruncatedError("Truncated POF payload")
        start, self.pos = self.pos, end
        return self.data[start:end]

    def byte(self) -> int:
        if self.pos == len(self.data):
            raise TruncatedError("Truncated POF value")
        value = self.data[self.pos]
        self.pos += 1
        return value

    def packed(self, bits: int = 32) -> int:
        group = self.byte()
        negative = group & 0x40
        magnitude = group & 0x3F
        shift = 6
        while group & 0x80:
            if shift >= bits - 1:
                raise PofError("Overlong packed integer")
            group = self.byte()
            if group == 0:
                raise PofError("Nonminimal packed integer")
            magnitude |= (group & 0x7F) << shift
            shift += 7
        if magnitude >= 1 << (bits - 1):
            raise PofError(f"Packed integer exceeds {bits} bits")
        return ~magnitude if negative else magnitude

    def decimal(self, tag: int) -> BigDecimal:
        return BigDecimal(self.packed(128), self.packed(), _DECIMALS[tag][0])

    def count(self, slots: int = 1) -> int:
        count = self.packed()
        if count < 0:
            raise PofError("Negative element count")
        if count * slots > self.remaining:
            raise LimitError("POF value limit exceeded")
        if count * slots > len(self.data) - self.pos:
            raise TruncatedError("Truncated POF container")
        return count

    def read(self, depth: int = 0) -> object:
        self.consume(depth)
        return self.read_value(self.packed(), depth)

    def read_value(self, tag: int, depth: int) -> object:
        if tag == _NULL:
            return None
        if tag == _BOOLEAN:
            return self._boolean()
        if tag == _INT16:
            return Int16(self.packed(16))
        if tag == _INT32:
            return Int32(self.packed())
        if tag == _INT64:
            return Int64(self.packed(64))
        if tag == _INT128:
            return BigInteger(self.packed(128))
        if tag == _CHAR:
            return Char(self._character(array=False))
        if tag in _DECIMALS:
            return self.decimal(tag)
        if tag == _ARRAY:
            return ObjectArray(tuple(self.read(depth + 1) for _ in range(self.count())))
        if tag in (_SPARSE_ARRAY, _UNIFORM_SPARSE_ARRAY):
            return self._sparse_array(
                depth, self._element_type(self.packed()) if tag == _UNIFORM_SPARSE_ARRAY else None
            )
        if tag == _DATE:
            return self._date()
        if tag == _TIME:
            return self._clock()
        if tag == _DATETIME:
            return Timestamp(self._date(), self._clock())
        if tag == _YEAR_MONTH_INTERVAL:
            return YearMonthInterval(self.packed(), self.packed())
        if tag == _TIME_INTERVAL:
            return TimeInterval(self.packed(), self.packed(), self.packed(), self.packed())
        if tag == _DAY_TIME_INTERVAL:
            return DayTimeInterval(self.packed(), self.packed(), self.packed(), self.packed(), self.packed())
        if tag == _FLOAT32:
            return Float32(struct.unpack(">f", self.take(4))[0])
        if tag == _FLOAT64:
            return Float64(struct.unpack(">d", self.take(8))[0])
        if tag == _OCTET:
            return Octet(self.byte())
        if tag == _BINARY:
            return Binary(self.take(self.packed()))
        if tag == _STRING:
            try:
                return self.take(self.packed()).decode("utf-8")
            except UnicodeDecodeError as error:
                raise PofError("Invalid UTF-8 string") from error
        if tag == _UNIFORM_ARRAY:
            return self.read_uniform_array(self.packed(), depth)
        if tag == _UNIFORM_COLLECTION:
            kind = self._element_type(self.packed())
            return UniformCollection(kind, self._elements(kind, depth))
        if tag == _COLLECTION:
            return [self.read(depth + 1) for _ in range(self.count())]
        if tag in (_UNIFORM_KEYS_MAP, _UNIFORM_MAP):
            key_type = self._element_type(self.packed())
            value_type = self._element_type(self.packed()) if tag == _UNIFORM_MAP else None
            entries = []
            seen: set[bytes] = set()
            key_tag = _element_tag(key_type)
            value_tag = _element_tag(value_type) if value_type is not None else None
            for _ in range(self.count(2)):
                self.consume(depth + 1, 2)
                start = self.pos
                k = self.read_value(key_tag, depth + 1)
                if isinstance(key_type, UniformRecord):
                    _check_record_key(seen, self.data[start : self.pos])
                v = self.read_value(self.packed() if value_tag is None else value_tag, depth + 1)
                entries.append((k, v))
            return UniformMap(key_type, tuple(entries), value_type)
        if tag == _MAP:
            result: dict[object, object] = {}
            for _ in range(self.count(2)):
                key = self.read(depth + 1)
                try:
                    if key in result:
                        raise PofError("Duplicate map key")
                    result[key] = self.read(depth + 1)
                except TypeError as error:
                    raise UnsupportedType("Unhashable map key") from error
            return result
        if tag >= 0:
            version = self.packed()
            if version < 0:
                # 0x15 is also a legal user type ID. A second marker followed
                # by an intrinsic type, however, gives an impossible version.
                if self.framed and depth == 0 and tag == _MARKER[0]:
                    raise FramingError("Duplicate external serializer marker")
                raise PofError("Negative user type version")
            return self.read_record(tag, version, depth)
        if _TWENTY_TWO <= tag <= _MINUS_ONE:
            return Compact(Int32(_ZERO - tag))
        if tag in (_FALSE, _TRUE):
            return Compact(tag == _TRUE)
        if tag == _EMPTY_STRING:
            return Compact("")
        if tag == _EMPTY_COLLECTION:
            return Compact([])
        if tag in (_POS_INFINITY, _NEG_INFINITY, _NAN):
            return Compact(Float64({_POS_INFINITY: math.inf, _NEG_INFINITY: -math.inf, _NAN: math.nan}[tag]))
        raise UnsupportedType(f"Unsupported POF type {tag}")

    def _date(self) -> Date:
        return Date(self.packed(), self.packed(), self.packed())

    def _clock(self) -> Time:
        hour, minute, second, fraction = self.packed(), self.packed(), self.packed(), self.packed()
        # Clock fractions are milliseconds when positive and nanoseconds when negative.
        nanos = fraction * 1_000_000 if fraction > 0 else -fraction
        zone = self.byte()
        if zone == 2:
            return Time(hour, minute, second, nanos, ZoneOffset(self.packed(), self.packed()))
        if zone not in (0, 1):
            raise PofError("Invalid POF zone type")
        return Time(hour, minute, second, nanos, "UTC" if zone else None)

    def _character(self, *, array: bool) -> str:
        # Java char[] stores UTF-16 code units individually, even unpaired surrogates.
        # A standalone character still requires one Unicode scalar in the BMP.
        first = self.byte()
        if 0x80 <= first < 0xC2 or first >= 0xF0:
            raise PofError("Invalid POF character")
        extra = 0 if first < 0x80 else 1 if first < 0xE0 else 2
        try:
            return (bytes([first]) + self.take(extra)).decode("utf-8", "surrogatepass" if array else "strict")
        except UnicodeDecodeError as error:
            raise PofError("Invalid POF character") from error

    def _element_type(self, tag: int) -> _ElementType:
        if tag >= 1000:
            self._check_uniform_id(tag)
            return UniformRecord(tag)
        if tag in _DECIMALS:
            return UniformDecimal(_DECIMALS[tag][0])
        if tag not in _ELEMENT_TYPES:
            raise UnsupportedType(f"Unsupported uniform element type {tag}")
        return _ELEMENT_TYPES[tag]

    def _elements(self, kind: _ElementType, depth: int) -> tuple[object, ...]:
        count = self.count()
        self.consume(depth + 1, count)
        tag = _element_tag(kind)
        return tuple(self.read_value(tag, depth + 1) for _ in range(count))

    def read_uniform_array(self, element_type: int, depth: int) -> object:
        if element_type in (_STRING, _INT128, _BINARY) or element_type in _DECIMALS or element_type >= 1000:
            declaration = self._element_type(element_type)
            return ObjectArray(self._elements(declaration, depth), declaration)
        if element_type == _OCTET:
            return self.take(self.packed())
        count = self.count()
        self.consume(depth + 1, count)
        if element_type in _INTEGER_ARRAYS:
            kind, bits = _INTEGER_ARRAYS[element_type]
            return kind(tuple(self.packed(bits) for _ in range(count)))
        if element_type == _BOOLEAN:
            return BooleanArray(tuple(self._boolean() for _ in range(count)))
        if element_type == _CHAR:
            return CharArray(tuple(ord(self._character(array=True)) for _ in range(count)))
        if element_type == _FLOAT32:
            return Float32Array._from_wire(count, self.take(4 * count))
        if element_type == _FLOAT64:
            return Float64Array._from_wire(count, self.take(8 * count))
        raise UnsupportedType(f"Unsupported uniform array type {element_type}")

    def _boolean(self) -> bool:
        boolean = self.packed()
        if boolean not in (0, 1):
            raise PofError("Invalid POF boolean")
        return bool(boolean)

    def read_record(self, type_id: int, version: int, depth: int) -> object:
        if type_id in (930, 935):
            # writeLongArray/writeFloatArray(raw=true) tag both arrays as octets
            # but count words, not bytes. Even the unbound frame reader must
            # consume the whole array before continuing with the next field.
            if version or self.packed() != 0 or self.packed() != _UNIFORM_ARRAY or self.packed() != _OCTET:
                raise PofError("Invalid raw POF vector")
            self.consume(depth + 1)
            count = self.count()
            self.consume(depth + 2, count)
            width = 8 if type_id == 930 else 4
            array = _RawArray(self.take(count * width), width)
            if self.packed() != -1:
                raise PofError("Unexpected POF vector property")
            return UserType(type_id, version, ((0, array),))
        fields = tuple((index, value) for index, value, _ in self.properties(depth))
        return UserType(type_id, version, fields)

    def properties(self, depth: int) -> Iterator[tuple[int, object, int]]:
        for index, start in self.property_indexes():
            yield index, self.read(depth + 1), start

    def property_indexes(self) -> Iterator[tuple[int, int]]:
        """Yield each index and its offset. Consume its value before advancing."""
        previous = -1
        while True:
            start = self.pos
            index = self.packed()
            if index == -1:
                return
            if index > _MAX_INDEX or index <= previous:
                raise PofError("Property indexes must be nonnegative and strictly increasing")
            yield index, start
            previous = index

    def _sparse_array(self, depth: int, kind: _ElementType | None) -> object:
        length = self.packed()
        if length < 0:
            raise PofError("Negative sparse array length")
        self.consume(depth + 1, length)
        entries = []
        for index, _ in self.property_indexes():
            if index >= length:
                raise PofError("Sparse array index outside declared length")
            # The element itself was charged above. Its children still consume budget.
            element_tag = self.packed() if kind is None else _element_tag(kind)
            entries.append((index, self.read_value(element_tag, depth + 1)))
        return SparseArray(length, tuple(entries), kind)


def _property_path(path: int | Sequence[int]) -> tuple[int, ...]:
    """Local frame edits and remote SimplePofPath controls use the same index range."""
    indexes = (path,) if isinstance(path, int) else path
    if (
        not isinstance(indexes, Sequence)
        or isinstance(indexes, (str, bytes, bytearray, memoryview))
        or not 1 <= len(indexes) <= _MAX_DEPTH
    ):
        raise ValueError("A POF path requires one to 64 property indexes")
    owned = tuple(indexes)
    if any(type(i) is not int or not 0 <= i <= _MAX_INDEX for i in owned):
        raise ValueError(f"POF property indexes must be integers from 0 to {_MAX_INDEX}")
    return owned


def _packed_bytes(value: int) -> bytes:
    writer = _Writer()
    writer.packed(value)
    return bytes(writer.data)


def _slot_payload(frame: bytes, tag: int | None) -> memoryview:
    """Remove the marker and, only for uniform slots, the matching declaration."""
    body = memoryview(frame)[len(_MARKER) :]
    if tag is None:
        return body
    declaration = _packed_bytes(tag)
    if body[: len(declaration)] != declaration:
        raise PofError(f"Expected uniform POF type {tag}")
    return body[len(declaration) :]


@dataclass(frozen=True, slots=True)
class _FrameSlot:
    """Byte offsets into a validated frame. The start includes any index or map key."""

    start: int
    value: int
    end: int
    tag: int | None
    indexed: bool

    def framed(self, data: bytes) -> bytes | None:
        if self.value == self.end:
            return None
        declaration = b"" if self.tag is None else _packed_bytes(self.tag)
        return b"".join((_MARKER, declaration, memoryview(data)[self.value : self.end]))


@dataclass(frozen=True, slots=True)
class _MapHeader:
    count_at: int
    entries_at: int
    count: int
    key_tag: int | None
    value_tag: int | None


_MAP_TYPES = (_MAP, _UNIFORM_KEYS_MAP, _UNIFORM_MAP)


class _FrameReader(_Reader):
    """Structural reads never resolve classes or retain application objects."""

    _uniform_ids = range(1000, 2**31)

    def read_value(self, tag: int, depth: int) -> object:
        if tag == _FLOAT128:
            # Preserve all 128 bits, even non-finite encodings. No conversion
            # to a Python floating point value is exact for every RawQuad.
            return _FLOAT128, self.take(16)
        if tag in _MAP_TYPES:
            # Structural validation must not depend on hashability or equality
            # of decoded objects. A key may itself be a record containing a list.
            seen: set[memoryview] = set()
            data = memoryview(self.data)
            for slot in self._map_slots(self._map_header(tag), depth):
                key = data[slot.start : slot.value]
                if key in seen:
                    raise PofError("Duplicate map key encoding")
                seen.add(key)
            return None
        return super().read_value(tag, depth)

    def _map_header(self, tag: int) -> _MapHeader:
        if tag not in _MAP_TYPES:
            raise UnsupportedType("Expected a POF map")
        key_tag = self.packed() if tag != _MAP else None
        value_tag = self.packed() if tag == _UNIFORM_MAP else None
        for declaration in (key_tag, value_tag):
            if declaration is not None:
                self._element_type(declaration)
        count_at = self.pos
        count = self.count(2)
        return _MapHeader(count_at, self.pos, count, key_tag, value_tag)

    def _map_slots(self, header: _MapHeader, depth: int) -> Iterator[_FrameSlot]:
        for _ in range(header.count):
            self.consume(depth + 1, 2)
            start = self.pos
            self.read_value(self.packed() if header.key_tag is None else header.key_tag, depth + 1)
            value = self.pos
            self.read_value(self.packed() if header.value_tag is None else header.value_tag, depth + 1)
            yield _FrameSlot(start, value, self.pos, header.value_tag, False)

    def map_slot(self, key: bytes) -> tuple[_MapHeader, _FrameSlot | None]:
        """Find an exact key in a frame already checked for duplicate encodings."""
        header = self._map_header(self.packed())
        wanted = _slot_payload(key, header.key_tag)
        data = memoryview(self.data)
        for slot in self._map_slots(header, 0):
            if data[slot.start : slot.value] == wanted:
                return header, slot
        return header, None

    def locate(self, indexes: tuple[int, ...]) -> _FrameSlot:
        """Follow a path in an already validated frame without re-reading parent subtrees."""
        if not indexes:
            raise PofError("Empty property path")
        tag: int | None = None
        for depth, wanted in enumerate(indexes):
            parent = self.packed() if tag is None else tag
            tag, indexed = self._slot_header(parent, wanted, depth)
            if indexed:
                start, found = self._seek_index(wanted, depth, tag)
                if not found:
                    if depth < len(indexes) - 1:
                        raise PofError(f"Missing parent at index {wanted} at depth {depth}")
                    return _FrameSlot(start, start, start, tag, True)
            else:
                self._skip_dense(wanted, depth, tag, parent == _UNIFORM_ARRAY)
                start = self.pos

        value = self.pos
        self.read_value(self.packed() if tag is None else tag, len(indexes))
        return _FrameSlot(start, value, self.pos, tag, indexed)

    def _slot_header(self, parent: int, wanted: int, depth: int) -> tuple[int | None, bool]:
        """Return the shared element tag, if any, and whether positions carry explicit indexes."""
        if parent >= 1000:
            self.packed()  # version, including when the application tag was shared
            return None, True
        if parent in (_UNIFORM_COLLECTION, _UNIFORM_ARRAY, _UNIFORM_SPARSE_ARRAY):
            tag = self.packed()
        elif parent in (_COLLECTION, _ARRAY, _SPARSE_ARRAY):
            tag = None
        else:
            raise UnsupportedType(f"Cannot index POF type {parent} at depth {depth}")
        length = self.packed()
        if wanted >= length:
            raise PofError(f"Position {wanted} outside length {length} at depth {depth}")
        return tag, parent in (_SPARSE_ARRAY, _UNIFORM_SPARSE_ARRAY)

    def _seek_index(self, wanted: int, depth: int, tag: int | None) -> tuple[int, bool]:
        """Stop before the matching value or at the ordered insertion point."""
        while True:
            start = self.pos
            index = self.packed()
            if index == -1 or index >= wanted:
                return start, index == wanted
            self.read_value(self.packed() if tag is None else tag, depth + 1)

    def _skip_dense(self, count: int, depth: int, tag: int | None, array: bool) -> None:
        if array and tag == _OCTET:
            # byte[] is bounded by bytes, not by the item budget.
            self.pos += count
            return
        for _ in range(count):
            if array and tag == _CHAR:
                # A sibling may be an unpaired UTF-16 unit. The selected
                # slot must still make a valid standalone Character.
                self._character(array=True)
            else:
                self.read_value(self.packed() if tag is None else tag, depth + 1)

    def _sparse_array(self, depth: int, kind: _ElementType | None) -> object:
        # Opaque sparse keys may contain unhashable values.
        start = self.pos
        super()._sparse_array(depth, kind)
        return _SPARSE_ARRAY, kind, self.data[start : self.pos]


def encode_raw(value: object) -> bytes:
    """Write one POF root without the external serializer marker."""
    writer = _Writer()
    writer.write(value)
    return bytes(writer.data)


def decode_raw(data: bytes) -> object:
    """Consume exactly one complete POF root."""
    return _Reader(data, framed=False).root()


def encode(value: object) -> bytes:
    """Write one externally framed POF value for a gRPC value field."""
    return _MARKER + encode_raw(value)


def decode(data: bytes) -> object:
    """Require a present, framed value. Entry absence belongs to the caller."""
    return _Reader(data, framed=True).root()
