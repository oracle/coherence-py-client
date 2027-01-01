# Copyright (c) 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Stock simple queue processors invoked inline on the Java QueueKey partition."""

from __future__ import annotations

import secrets
import zlib
from typing import TypeVar

from . import _extend_operations as op
from . import _pof as pof
from ._extend_wire import ProtocolError, Response

# System types in coherence-pof-config.xml. The probe checks for a
# QueueKeyExtractor index without installing one on a regular cache.
_MAYBE_PAGED = 792
_KEY, _OFFER_RESULT, _POLL_RESULT = 840, 841, 842
_POLL, _OFFER, _PEEK = 844, 845, 846
_HEAD, _TAIL = (1 << 63) - 1, -(1 << 63)
_NULL = pof._MARKER + op.ints(pof._NULL)
T = TypeVar("T")


class _Inspection(op.Request[T]):
    """Only the index probe and peek are read-only Invoke operations."""

    @property
    def mutation(self) -> bool:
        return False


def _key(name: str, position: int) -> op.Key:
    # QueueKey.calculateQueueHash and getAssociatedKey. Keep the Integer
    # and Long widths even when their values have compact representations.
    crc = zlib.crc32(name.encode("utf-8")) ^ 0xFFFFFFFF
    associated = pof.Int32(crc if crc < 1 << 31 else crc - (1 << 32))
    key = pof.UserType(_KEY, 0, ((0, associated), (1, pof.Int64(position))))
    return op.Key.decorated(pof.encode(key), pof.encode(associated))


def _fields(name: str, position: int, processor: bytes) -> bytes:
    return op.ints(1) + _key(name, position).binary + op.ints(2) + processor


def _simple(reply: Response) -> bool:
    # Framed Boolean.FALSE only. True means paged, null means no index.
    return reply._binary() == pof.encode(False)


def probe(name: str) -> op.Request[bool]:
    return _Inspection(op.INVOKE, _fields(name, _HEAD, op.ints(_MAYBE_PAGED, 1, -1)), _simple)


def _result(reply: Response, type_id: int) -> tuple[Response, int]:
    value = Response(reply._binary())
    value.expect(pof._MARKER[0], type_id, 1, 0, pof._INT64)
    return value, value.packed(64)


def _end(value: Response) -> None:
    value.expect(-1)
    if value.pos != len(value.data):
        raise ProtocolError("Trailing queue result data")


def _offered(reply: Response) -> int | None:
    value, position = _result(reply, _OFFER_RESULT)
    value.expect(1)
    tag = value.packed()
    # QueueOfferResult writes a compact int or an explicit Integer.
    code = value.packed() if tag == pof._INT32 else -42 - tag
    _end(value)
    if code in (2, 3):  # Capacity or retry. Neither confirms insertion.
        return None
    if code != 1 or position == _TAIL:
        raise ProtocolError("Invalid queue offer result")
    return position


def offer(name: str, head: bool, data: bytes, ttl: int) -> op.Request[int | None]:
    if data == _NULL:
        raise ValueError("Queues cannot contain a POF null")
    # As in QueueKey.randomHead/randomTail, only the sign selects the end.
    # The storage owner chooses the real index.
    hint = secrets.randbelow((1 << 31) - 1) + 1
    control = op.ints(_OFFER, 2, 0) + op.binary(data) + op.ints(1, pof._NULL)
    if ttl:
        control += op.ints(2) + pof.encode_raw(pof.Int64(ttl))
    return op.Request(op.INVOKE, _fields(name, -hint if head else hint, control + op.ints(-1)), _offered)


def _element(reply: Response) -> bytes | None:
    value, position = _result(reply, _POLL_RESULT)
    data = None
    if position != _TAIL:  # Long.MIN_VALUE with no element is empty.
        value.expect(1)
        data = op.result(value)
        if data == _NULL:
            raise ProtocolError("Null queue element")
    _end(value)
    return data


def read(name: str, tail: bool, poll: bool) -> op.Request[bytes | None]:
    processor = op.ints(_POLL if poll else _PEEK, 1, -1)
    fields = _fields(name, _TAIL if tail else _HEAD, processor)
    if poll:
        return op.Request(op.INVOKE, fields, _element)
    return _Inspection(op.INVOKE, fields, _element)
