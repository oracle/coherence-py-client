# Copyright (c) 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""NamedCache notifications. Only entry keys carry routing decorations."""

from __future__ import annotations

from . import _extend_operations as op
from . import _extend_wire as wire
from . import _pof as pof
from ._extend_trace import Trace
from .event import _EntryEvent as EntryEvent
from .pof import PofFrame

EVENT = 13
NO_STORAGE = 56


def _integer(reader: wire.Response) -> int:
    tag = reader.packed()
    if tag == pof._INT32:
        return reader.packed()
    if -64 <= tag <= -42:
        return -42 - tag
    raise wire.ProtocolError("Expected event integer")


def _ids(reader: wire.Response) -> tuple[int, ...]:
    tag = reader.packed()
    if tag == pof._NULL:
        return ()
    if tag != pof._UNIFORM_ARRAY:
        raise wire.ProtocolError("Invalid event filter array")
    reader.expect(pof._INT64)
    ids = tuple(reader.packed(64) for _ in range(reader.count()))
    if any(i < 0 for i in ids):
        raise wire.ProtocolError("Invalid event filter ID")
    # MapListenerProxy can leave zero slots for another proxy's filters.
    return tuple(i for i in ids if i)


def _payload(reader: wire.Response, key: bool) -> bytes:
    tag = reader.packed()
    if tag == pof._NULL:
        return b""
    if tag != pof._BINARY:
        raise wire.ProtocolError("Expected Binary event field")
    data = reader.take(reader.packed())
    return op.canonical(data) if key else PofFrame(data).data


def _properties(
    reader: wire.Response, version: int, numbers: dict[int, int], data: dict[int, bytes], flags: set[int]
) -> tuple[tuple[int, ...], Trace | None]:
    context = None
    ids: tuple[int, ...] = ()
    for index, _ in reader.property_indexes():
        if index in numbers:
            numbers[index] = _integer(reader)
        elif index == 1:
            ids = _ids(reader)
        elif index == 10 and version >= 12:
            context = reader.trace_context()
        elif index in data:
            data[index] = _payload(reader, index == 2)
        elif index in (5, 7, 8, 9):
            reader.expect(pof._TRUE)
            flags.add(index)
        else:
            raise wire.ProtocolError("Unknown event property")
    return ids, context


def event(reader: wire.Response, version: int) -> EntryEvent | None:
    """A truncate marker carries no entry. Reply fields 7, 8 and 9 require v6, v7 and v9."""
    reader.expect(version)
    numbers = {0: 0, 6: 0}
    flags: set[int] = set()
    data = {2: b"", 3: b"", 4: b""}
    ids, context = _properties(reader, version, numbers, data, flags)
    if reader.pos != len(reader.data) or numbers[6] not in (0, 1, 2):
        raise wire.ProtocolError("Invalid event body")
    if 7 in flags:
        if numbers[0] or ids or any(data.values()) or flags.intersection((8, 9)) or numbers[6] == 2:
            raise wire.ProtocolError("Invalid truncate marker")
        return None
    kind = numbers[0]
    if kind == (2 | 8 | 64) and {5, 8} <= flags:
        kind = 2
    if not data[2] or kind not in (1, 2, 3):
        raise wire.ProtocolError("Invalid entry event")
    return EntryEvent(kind, ids, data[2], data[3], data[4], 5 in flags, numbers[6], 8 in flags, 9 in flags, context)


def closed_channel(reader: wire.Response) -> int:
    version = reader.packed()
    if version not in (wire.MESSAGING, 4):
        raise wire.ProtocolError("Invalid channel close version")
    reader.expect(0, pof._INT32)
    channel = reader.packed()
    # An exceptional close, service loss or EOF is a gap, never evidence of destroy.
    reader.expect(1, pof._NULL)
    if version == 4:
        reader.optional_trace(2)
    reader.expect(-1)
    if channel <= 0 or reader.pos != len(reader.data):
        raise wire.ProtocolError("Invalid cache channel close")
    return channel


def listener(target: bytes, filter_id: int, add: bool, lite: bool, *, priming: bool = False) -> op.Request[None]:
    fields = op.ints(1) + target
    if filter_id:
        fields += op.ints(2, pof._INT64, filter_id)
    offset = 3 if filter_id else 2
    for field, enabled in ((offset, add), (offset + 1, lite), (offset + 3, priming)):
        if enabled:
            fields += op.ints(field, pof._TRUE)
    return op.Request(12 if filter_id else 11, fields, op.ack)
