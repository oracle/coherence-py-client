# Copyright (c) 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Message POF for the single-version native Extend cache adapter."""

from __future__ import annotations

import asyncio
import re
import secrets
import struct
import time
from typing import Callable, TypeVar

from . import _pof as pof
from .pof import PofFrame

MESSAGING, SERVICE, CACHE = 3, 1, 10
# Message numbers are local to each protocol.
OPEN_CONNECTION, OPEN_CHANNEL, ACCEPT_CHANNEL, CHANNEL_CLOSED = 1, 11, 13, 20
ENSURE_CACHE = 1
PUT, REMOVE, GET_ALL = 5, 6, 21
_MAX_FRAME = 16 << 20
T = TypeVar("T")


class ProtocolError(ValueError):
    """The response cannot be attributed to the outstanding operation."""


class Rejected(RuntimeError):
    """The peer reported failure. Do not instantiate remote exceptions."""


def connection_fields() -> tuple[object, ...]:
    # Coherence UUID (14) has a millisecond timestamp and six signed words.
    words = struct.unpack(">6i", secrets.token_bytes(24))
    uid = pof.UserType(
        14,
        0,
        ((0, pof.Int64(time.time_ns() // 1_000_000)),) + tuple((i, pof.Int32(word)) for i, word in enumerate(words, 1)),
    )
    versions = {
        name: pof.Int32Array((version, version))
        for name, version in (
            ("MessagingProtocol", MESSAGING),
            ("CacheServiceProtocol", SERVICE),
            ("NamedCacheProtocol", CACHE),
        )
    }
    return uid, pof.Int32(5), versions


def frame(channel: int, kind: int, version: int, *fields: object) -> bytes:
    # Only application values inside Binary carry the external 0x15 marker.
    writer = pof._Writer()
    writer.packed(channel)
    properties = list(enumerate(fields))
    if version == CACHE and kind in (PUT, REMOVE):
        # ReturnRequired. Leave Put's expiry (3) absent to use the cache default.
        properties.append((4 if kind == PUT else 2, pof.Compact(True)))
    writer.write_record(kind, version, properties, 0)
    size = len(writer.data)
    if size > _MAX_FRAME:
        raise pof.LimitError("Extend frame too large")
    return pof._packed_bytes(size) + writer.data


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

    def decode(self, channel: int, version: int, kind: int, request: int, result: Callable[[Response], T]) -> T:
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
            raise Rejected("Extend request failed")
        if field != 3:
            raise ProtocolError("Missing Extend result")
        value = result(self)
        self.expect(-1)
        if self.pos != len(self.data):
            raise ProtocolError("Trailing Extend response data")
        return value

    def connection(self) -> None:
        self.expect(pof._ARRAY, 2)
        for _ in range(2):  # connection and process UUIDs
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
