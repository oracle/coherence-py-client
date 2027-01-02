# Copyright (c) 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""POF bodies of NamedCache requests. Controls are inline, data is Binary."""

from __future__ import annotations

import zlib
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any, Generic, TypeVar

from . import _extend_wire as wire
from . import _pof as pof
from .pof import PofFrame
from .serialization import Serializer, _BulkKeys
from .transport import KeyAssociation

SIZE, CONTAINS_VALUE, PUT_ALL, CLEAR = 1, 3, 7, 8
QUERY, INDEX, READY, CONTINUOUS = 41, 42, 61, 62
AGGREGATE_KEYS, AGGREGATE_FILTER, INVOKE, INVOKE_KEYS, INVOKE_FILTER = 51, 52, 53, 54, 55
PARTIAL = 1000
_MAX_ROWS = 1 << 20
_MAX_BYTES = 128 << 20
_MAX_REPLIES = 4096
_MAX_COOKIE = 64 << 10
_DECORATION = 13
_MUTATIONS = (wire.PUT, wire.REMOVE, PUT_ALL, CLEAR, INVOKE, INVOKE_KEYS, INVOKE_FILTER, INDEX)
T = TypeVar("T")


def ints(*values: int) -> bytes:
    return b"".join(pof._packed_bytes(value) for value in values)


def binary(frame: bytes) -> bytes:
    return ints(pof._BINARY, len(frame)) + frame


def inline(frame: bytes) -> bytes:
    if len(frame) < 2 or not frame.startswith(pof._MARKER):
        raise wire.ProtocolError("Expected a complete POF frame")
    return frame[1:]


def record(type_id: int, *fields: bytes) -> bytes:
    """Stock processor or filter with consecutive properties in message POF."""
    return ints(type_id, 0) + b"".join(ints(i) + field for i, field in enumerate(fields)) + ints(-1)


def _sequence(tag: int, count: int, items: Iterable[bytes]) -> bytes:
    body = bytearray(ints(tag, count))
    for item in items:
        if len(body) + len(item) > wire._MAX_FRAME:
            raise pof.LimitError("Extend request exceeds frame limit")
        body.extend(item)
    return bytes(body)


def expiry(ttl: int | None, default: int = 0) -> int:
    value = default if ttl is None else ttl
    if type(value) is not int or not -1 <= value <= 2147483647:
        raise ValueError("Extend expiry requires whole milliseconds from -1 through 2147483647")
    return value


@dataclass(frozen=True, slots=True)
class Key:
    frame: bytes
    binary: bytes

    @classmethod
    def freeze(cls, codec: Serializer, key: object) -> Key:
        return cls.from_frame(codec, key, codec.serialize_key(key))

    @classmethod
    def from_frame(cls, codec: Serializer, key: object, frame: bytes) -> Key:
        associated = key.get_associated_key() if isinstance(key, KeyAssociation) else None
        route = frame if associated is None else codec.serialize_key(associated)
        return cls.decorated(frame, route)

    @classmethod
    def decorated(cls, frame: bytes, route: bytes) -> Key:
        # Binary.calculateNaturalPartition(0) uses Coherence's complemented
        # CRC and maps zero to 17. Integer.MIN_VALUE means no decoration.
        partition = (zlib.crc32(route) ^ 0xFFFFFFFF) or 17
        if partition == 0x80000000:
            raise ValueError("Reserved Extend partition decoration")
        if partition > 0x7FFFFFFF:
            partition -= 1 << 32
        return cls(frame, binary(ints(_DECORATION, partition) + frame))


def keys(codec: Serializer, items: Iterable[object], *, unique: bool = True) -> tuple[Key, ...]:
    result: dict[bytes, Key] = {}
    size = 0
    for item in tuple(items):
        key = Key.freeze(codec, item)
        if key.frame in result:
            if unique or result[key.frame].binary != key.binary:
                raise ValueError("Duplicate Extend key")
            continue
        size += len(key.binary)
        if len(result) >= _MAX_ROWS or size > wire._MAX_FRAME:
            raise pof.LimitError("Extend key selection exceeds request limit")
        result[key.frame] = key
    return tuple(result.values())


def selection(batch: tuple[Key, ...]) -> bytes:
    return ints(1) + _sequence(pof._COLLECTION, len(batch), (key.binary for key in batch))


def canonical(data: bytes) -> bytes:
    if data.startswith(bytes([_DECORATION])):
        reader = pof._Reader(data, framed=False)
        reader.byte()
        if reader.packed() == -(1 << 31):
            raise wire.ProtocolError("Invalid integer decoration")
        data = data[reader.pos :]
    if data == pof._MARKER + ints(pof._NULL):
        raise wire.ProtocolError("Null Extend key")
    return PofFrame(data).data


@dataclass(frozen=True, slots=True)
class Request(Generic[T]):
    code: int
    fields: bytes
    decode: Callable[[wire.Response], T]
    targets: tuple[bytes, ...] | None = None
    query_result: wire.QueryResult | None = None
    action: int = 0

    def __post_init__(self) -> None:
        # Reserve the largest possible channel, header, request ID and terminator.
        if len(self.fields) > wire._MAX_FRAME - 32:
            raise pof.LimitError("Extend request exceeds frame limit")
        if self.code == CONTINUOUS:
            if type(self.action) is not int or self.action not in (1, 2, 3):
                raise ValueError("Invalid continuous aggregation operation")
        elif self.action:
            raise ValueError("Unexpected continuous aggregation operation")

    @property
    def reply(self) -> int:
        return PARTIAL if self.code in (QUERY, INVOKE_FILTER) else 0

    @property
    def mutation(self) -> bool:
        return self.action != 3 if self.code == CONTINUOUS else self.code in _MUTATIONS

    def packet(self, channel: int, version: int, sequence: int) -> bytes:
        fields = self.fields
        if item := wire.trace_property(self.code, version):
            index, headers = item
            fields += ints(index) + pof.encode_raw(headers)
        if self.code == CONTINUOUS:
            # The subclass property follows the inherited trace at index 3.
            fields += ints(4, pof._INT32, self.action)
        return wire.packet(ints(channel, self.code, version, 0, pof._INT64, sequence) + fields + ints(-1))


def ack(response: wire.Response) -> None:
    response.expect(pof._NULL)


def result(response: wire.Response) -> bytes:
    return PofFrame(response._binary()).data


def size(response: wire.Response) -> int:
    response.expect(pof._INT32)
    count = response.packed()
    if count < 0:
        raise wire.ProtocolError("Negative cache size")
    return count


def flag(response: wire.Response) -> bool:
    response.expect(pof._BOOLEAN)
    value = response.packed()
    if value not in (0, 1):
        raise wire.ProtocolError("Invalid boolean")
    return bool(value)


def lookup(key: Key) -> Request[PofFrame | None]:
    def singleton(response: wire.Response) -> PofFrame | None:
        response.expect(pof._MAP)
        count = response.packed()
        if count == 0:
            return None
        if count != 1 or canonical(response._binary()) != key.frame:
            raise wire.ProtocolError("Unexpected Extend lookup key")
        return PofFrame(response._binary())

    return Request(wire.GET_ALL, selection((key,)), singleton)


def put(key: Key, value: bytes, ttl: int) -> Request[PofFrame | None]:
    fields = ints(1) + key.binary + ints(2) + binary(value)
    if ttl:
        fields += ints(3, pof._INT64, ttl)
    return Request(wire.PUT, fields + ints(4, pof._TRUE), wire.Response.previous, (key.frame,))


def remove(key: Key) -> Request[PofFrame | None]:
    return Request(wire.REMOVE, ints(1) + key.binary + ints(2, pof._TRUE), wire.Response.previous, (key.frame,))


def invoke(key: Key, control: bytes) -> Request[bytes]:
    return Request(INVOKE, ints(1) + key.binary + ints(2) + control, result, (key.frame,))


def _bool_result(response: wire.Response, *, absent: bool = False) -> bool:
    frame = result(response)
    if absent and frame == pof._MARKER + ints(pof._NULL):
        return False
    value = pof.decode(frame)
    if type(value) is not bool:
        raise wire.ProtocolError("Expected a conditional boolean result")
    return value


def conditional(key: Key, old: bytes, new: bytes | None = None) -> Request[bool]:
    # Require presence in the same invocation even on servers where
    # RemoveValue compares an absent entry as if it were a mapped null.
    agent = record(91, record(84), record(478, inline(old))) if new is None else record(480, inline(old), inline(new))
    absent = new is None
    return Request(
        INVOKE, ints(1) + key.binary + ints(2) + agent, lambda r: _bool_result(r, absent=absent), (key.frame,)
    )


def _expiring_result(response: wire.Response) -> bytes:
    reader = pof._FrameReader(result(response), framed=True)
    if reader.packed() != pof._ARRAY or reader.count() != 2:
        raise wire.ProtocolError("Expected previous value and null acknowledgement")
    start = reader.pos
    reader.read(1)
    previous = pof._MARKER + reader.data[start : reader.pos]
    if reader.packed() != pof._NULL or reader.pos != len(reader.data):
        raise wire.ProtocolError("Invalid conditional expiry acknowledgement")
    return previous


def put_if_absent(key: Key, value: bytes, ttl: int) -> Request[bytes]:
    if not ttl:
        return invoke(key, record(475, inline(value)))
    # One atomic CompositeProcessor reads the previous value, then
    # conditionally writes when the current value is null or absent.
    identity = record(52)
    read = record(95, identity)
    write = record(91, record(74, identity), record(473, inline(value), ints(pof._INT64, ttl)))
    agent = record(90, ints(pof._ARRAY, 2) + read + write)
    return Request(INVOKE, invoke(key, agent).fields, _expiring_result, (key.frame,))


def _empty_map(response: wire.Response) -> None:
    response.expect(pof._MAP, 0)


def put_all(codec: Serializer, entries: dict[Any, Any], ttl: int) -> Request[None] | None:
    pairs = tuple(entries.items())
    if not pairs:
        return None
    # Capture targets and original value references before any value writer runs.
    batch = keys(codec, (key for key, _ in pairs))

    return put_frames(batch, (codec.serialize(value) for _, value in pairs), ttl)


def put_frames(batch: tuple[Key, ...], values: Iterable[bytes], ttl: int) -> Request[None]:
    def rows() -> Iterable[bytes]:
        for key, frame in zip(batch, values, strict=True):
            yield (inline(key.frame) + inline(frame)) if ttl else (key.binary + binary(frame))

    payload = _sequence(pof._MAP, len(batch), rows())
    if ttl:
        processor = record(493, payload, ints(pof._INT64, ttl))
        return Request(INVOKE_KEYS, selection(batch) + ints(2) + processor, _empty_map, tuple(k.frame for k in batch))
    return Request(PUT_ALL, ints(1) + payload, ack, tuple(k.frame for k in batch))


def remove_frames(codec: Serializer, batch: tuple[Key, ...], agent: bytes) -> Request[None]:
    fields = selection(batch) + ints(2) + inline(agent)
    frames = tuple(key.frame for key in batch)
    traversal = Traversal(codec, INVOKE_KEYS, fields, frames)

    def acknowledge(response: wire.Response) -> None:
        # Traversal checks membership and uniqueness before any results
        # are consumed. The only valid composite is Object[]{true, null}.
        rows = traversal.read(response).rows
        if len(rows) != len(frames):
            raise wire.ProtocolError("Missing bundled removal confirmations")
        valid = (
            ints(pof._ARRAY, 2, pof._TRUE, pof._NULL),
            ints(pof._ARRAY, 2, pof._BOOLEAN, 1, pof._NULL),
        )
        if any(inline(value) not in valid for _, value in rows):
            raise wire.ProtocolError("Invalid bundled removal confirmation")

    return Request(INVOKE_KEYS, fields, acknowledge, frames)


@dataclass(frozen=True, slots=True)
class Page:
    rows: list[tuple[bytes, bytes]]
    cookie: bytes | None


class Traversal:
    """Account for every fragment before exposing any row in that fragment."""

    def __init__(
        self, codec: Serializer, code: int, fields: bytes, allowed: Iterable[bytes] | None, *, keys_only: bool = False
    ):
        self._code = code
        self._query_result = None
        self._keys_only = keys_only
        if code == QUERY:
            # InKeySet keys-only results can include absent keys in populated partitions.
            # Preserve its bounded binary selection, validate entries and discard values.
            transfer_keys = keys_only and allowed is None
            self._query_result = wire.QueryResult.KEYS if transfer_keys else wire.QueryResult.ENTRIES
            if transfer_keys:
                # Repeat the same selection before property 3 on every continuation.
                fields += ints(2, pof._TRUE)
        self._fields = fields
        self._allowed = tuple(allowed) if allowed is not None else None
        self._keys = _BulkKeys(codec, self._allowed)
        self._rows = 0
        self._bytes = 0
        self._cookies: set[bytes] = set()

    def request(self, cookie: bytes | None = None) -> Request[Page]:
        fields = self._fields
        if cookie is not None:
            fields += ints(3) + binary(cookie)
        return Request(self._code, fields, self.read, self._allowed, self._query_result)

    def read(self, response: wire.Response) -> Page:
        self._bytes += len(response.data)
        if self._bytes > _MAX_BYTES:
            raise wire.ProtocolError("Extend traversal byte limit exceeded")
        keys_only = self._query_result is wire.QueryResult.KEYS
        response.expect(pof._COLLECTION if keys_only else pof._MAP)
        count = response.packed()
        self._rows += count
        if count < 0 or self._rows > _MAX_ROWS or count > (len(response.data) - response.pos) // 4:
            raise wire.ProtocolError("Invalid Extend row count")
        rows: list[tuple[bytes, bytes]] = []
        for _ in range(count):
            key = canonical(response._binary())
            self._keys.check(key)
            # A key-only row has no value bytes, distinct from a framed POF null.
            value = b"" if keys_only else result(response)
            rows.append((key, b"" if self._keys_only else value))
        cookie = self._continuation(response) if self._code in (QUERY, INVOKE_FILTER) else None
        return Page(rows, cookie)

    def _continuation(self, response: wire.Response) -> bytes | None:
        field = response.packed()
        cookie = None
        if field == 6:
            cookie = response._binary()
            if (
                not cookie
                or len(cookie) > _MAX_COOKIE
                or cookie in self._cookies
                or len(self._cookies) >= _MAX_REPLIES - 1
            ):
                raise wire.ProtocolError("Invalid or repeated Extend continuation")
            self._cookies.add(cookie)
            field = response.packed()
        if field != 7:
            raise wire.ProtocolError("Missing partial response state")
        # The LimitFilter and its filter cookie have separate properties.
        response.expect(pof._NULL, 8, pof._NULL)
        return cookie
