# Copyright (c) 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Message POF for the native Extend cache adapter."""

from __future__ import annotations

import asyncio
import re
import secrets
import struct
import time
from enum import Enum
from typing import Callable, TypeVar

from . import _pof as pof
from .pof import PofFrame
from .transport import _Endpoint

MESSAGING, SERVICE = 3, 1
CACHE_CURRENT, CACHE_MIN = 11, 10
# Message numbers are local to each protocol.
OPEN_CONNECTION, OPEN_CHANNEL, ACCEPT_CHANNEL, CHANNEL_CLOSED = 1, 11, 13, 20
ENSURE_CACHE = 1
PUT, REMOVE, GET_ALL = 5, 6, 21
_MAX_FRAME = 16 << 20
T = TypeVar("T")


class QueryResult(Enum):
    # Response property 2 encodes the result format as a compact integer.
    # Its payload is in property 4 for collections or 5 for entry sets.
    KEYS = (pof._ZERO - 1, 4)
    ENTRIES = (pof._ZERO - 2, 5)


class ProtocolError(ValueError):
    """The response cannot be attributed to the outstanding operation."""


class Rejected(RuntimeError):
    """The peer reported failure. Do not instantiate remote exceptions."""


class Redirect(Exception):
    def __init__(self, endpoints: list[_Endpoint]):
        self.endpoints = endpoints
        super().__init__("Extend proxy redirect")


def connection_fields(*, directory: bool = False, topics: bool = False) -> tuple[object, ...]:
    # Coherence UUID (14) has a millisecond timestamp and six signed words.
    words = struct.unpack(">6i", secrets.token_bytes(24))
    uid = pof.UserType(
        14,
        0,
        ((0, pof.Int64(time.time_ns() // 1_000_000)),) + tuple((i, pof.Int32(word)) for i, word in enumerate(words, 1)),
    )
    versions = {"MessagingProtocol": pof.Int32Array((MESSAGING, MESSAGING))}
    if directory or topics:
        services = ("NameServiceProtocol",) if directory else ("TopicServiceProtocol", "NamedTopicProtocol")
        for protocol in services:
            versions[protocol] = pof.Int32Array((1, 1))
    else:
        versions["CacheServiceProtocol"] = pof.Int32Array((SERVICE, SERVICE))
        versions["NamedCacheProtocol"] = pof.Int32Array((CACHE_CURRENT, CACHE_MIN))
    return uid, pof.Int32(5), versions


def frame(channel: int, kind: int, version: int, *fields: object, extra: tuple[tuple[int, object], ...] = ()) -> bytes:
    # Only application values inside Binary carry the external 0x15 marker.
    writer = pof._Writer()
    writer.packed(channel)
    properties = list(enumerate(fields))
    properties.extend(extra)
    if version in (CACHE_MIN, CACHE_CURRENT) and kind in (PUT, REMOVE):
        # ReturnRequired. Leave Put's expiry (3) absent to use the cache default.
        properties.append((4 if kind == PUT else 2, pof.Compact(True)))
    writer.write_record(kind, version, properties, 0)
    return packet(writer.data)


def packet(body: bytes | bytearray) -> bytes:
    size = len(body)
    if size > _MAX_FRAME:
        raise pof.LimitError("Extend frame too large")
    return pof._packed_bytes(size) + body


async def read_frame(reader: asyncio.StreamReader) -> bytes:
    # A packed signed int32 has at most five bytes, even on a partial read.
    prefix = bytearray()
    for _ in range(5):
        prefix.extend(await reader.readexactly(1))
        if not prefix[-1] & 0x80:
            break
    length = pof._Reader(bytes(prefix), framed=False).packed()
    if not 0 < length <= _MAX_FRAME:
        raise ProtocolError("Invalid Extend frame length")
    return await reader.readexactly(length)


class Response(pof._Reader):
    """Parse only the precise result shapes used here, without application hooks."""

    def __init__(self, data: bytes) -> None:
        super().__init__(data, framed=False)

    def expect(self, *expected: int) -> None:
        for value in expected:
            if self.packed() != value:
                raise ProtocolError("Unexpected Extend response field")

    def decode(
        self,
        channel: int,
        version: int,
        kind: int,
        request: int,
        result: Callable[[Response], T],
        *,
        proxy_open: bool = False,
        redirected: bool = False,
        query_result: QueryResult | None = None,
    ) -> T:
        self.expect(channel, kind)
        # Channel zero can retain the factory created before negotiation.
        actual = self.packed()
        if actual != version and not (channel == 0 and actual == 4):
            raise ProtocolError("Unexpected channel version")
        self.expect(0, pof._INT64)
        if self.packed(64) != request:
            raise ProtocolError("Mismatched Extend request ID")
        field = self.packed()
        if field == 1:
            self.expect(pof._TRUE)
            if proxy_open:
                self.redirect()
            raise Rejected("Extend request failed")
        if query_result is not None:
            if field != 2:
                raise ProtocolError("Missing Extend query format")
            self.expect(*query_result.value)
        elif field != 3:
            raise ProtocolError("Missing Extend result")
        value = result(self)
        if redirected:
            self.expect(10, pof._TRUE)
        self.expect(-1)
        if self.pos != len(self.data):
            raise ProtocolError("Trailing Extend response data")
        return value

    def connection(self) -> None:
        self.expect(pof._ARRAY, 2)
        for _ in range(2):  # connection and process UUIDs
            self.uuid()

    def cache_version(self) -> int:
        # OpenConnection returns only protocols negotiated below our offer.
        # NamedCache is the sole range. The optional redirect echo follows it.
        if self.data[self.pos : self.pos + 1] != b"\x06":
            return CACHE_CURRENT
        name = b"NamedCacheProtocol"
        self.expect(6, pof._MAP, 1, pof._STRING, len(name))
        if self.take(len(name)) != name:
            raise ProtocolError("Unexpected Extend protocol downgrade")
        self.expect(pof._INT32, CACHE_MIN)
        return CACHE_MIN

    def uuid(self) -> None:
        self.expect(14, 0, 0, pof._INT64)
        self.packed(64)
        last = 0
        # Zero primitive properties can be omitted.
        while (index := self.packed()) != -1:
            if not last < index <= 6:
                raise ProtocolError("Invalid UUID property")
            self.expect(pof._INT32)
            self.packed()
            last = index

    def address(self) -> _Endpoint:
        self.expect(2, pof._STRING)
        host = self.take(self.packed()).decode("ascii")
        self.expect(pof._INT32)
        port = self.packed()
        if 0 <= port <= 65535:
            return _Endpoint(host, port)
        # MultiplexedSocketProvider complements the entire 32-bit word.
        # The result is positive for base ports from 32768 through 65534.
        base, subport = divmod(~port & 0xFFFFFFFF, 65536)
        if not subport:
            raise ProtocolError("Missing Extend subport")
        return _Endpoint(host, base, subport)

    def lookup(self) -> _Endpoint | None:
        tag = self.packed()
        if tag == pof._NULL:
            return None
        if tag != pof._ARRAY:
            raise ProtocolError("Invalid NameService response")
        return self.address()

    def redirect(self) -> None:
        # Only a cause-free ConnectionException in a failed proxy open can
        # redirect us. Never construct remote exceptions or interpret their text.
        self.expect(3, 3, 0, 0, pof._STRING)
        if self.take(self.packed()) != b"com.tangosol.net.messaging.ConnectionException":
            raise Rejected("Extend connection refused")
        self.expect(1, pof._STRING)
        self.take(self.packed())
        self.expect(2, pof._UNIFORM_COLLECTION, pof._STRING)
        count = self.packed()
        if not 0 <= count <= 1024:
            raise ProtocolError("Invalid exception stack size")
        for _ in range(count):
            self.take(self.packed())
        self.expect(3, pof._NULL, -1)
        if self.pos + 1 >= len(self.data):
            raise Rejected("Extend connection refused")
        self.expect(10, pof._TRUE, 11, pof._COLLECTION)
        count = self.packed()
        if not 1 <= count <= 32:
            raise ProtocolError("Invalid redirect count")
        endpoints = []
        for _ in range(count):
            self.expect(pof._ARRAY)
            endpoints.append(self.address())
        self.expect(-1)
        if self.pos != len(self.data):
            raise ProtocolError("Trailing redirect data")
        raise Redirect(endpoints)

    def channel(self) -> int:
        self.expect(pof._INT32)
        channel = self.packed()
        if channel <= 0:
            raise ProtocolError("Invalid Extend channel")
        return channel

    def cache_uri(self) -> int:
        self.expect(pof._STRING)
        uri = self.take(self.packed())
        match = re.fullmatch(rb"channel:([1-9][0-9]{0,9})#NamedCacheProtocol", uri)
        if match is None or int(match[1]) > 0x7FFFFFFF:
            raise ProtocolError("Invalid NamedCache channel URI")
        return int(match[1])

    def previous(self) -> PofFrame | None:
        tag = self.packed()
        if tag == pof._NULL:
            return None
        if tag != pof._BINARY:
            raise ProtocolError("Expected previous Binary or null")
        return PofFrame(self.take(self.packed()))

    def _binary(self) -> bytes:
        self.expect(pof._BINARY)
        return self.take(self.packed())

    def singleton(self, key: bytes) -> PofFrame | None:
        self.expect(pof._MAP)
        count = self.packed()
        if count == 0:
            return None
        if count != 1 or self._binary() != key:
            raise ProtocolError("Invalid singleton GetAll result")
        return PofFrame(self._binary())
