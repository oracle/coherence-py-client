# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Coherence BinaryDeltaCompressor changes over complete externally framed values."""

from . import _pof as wire

_DIFF = 0xF4
_REPLACE = 0xF5
_EXTRACT, _APPEND, _END = 1, 2, 3


def _common(left: memoryview, right: memoryview) -> int:
    """Count equal bytes, comparing long runs in blocks."""
    n = min(len(left), len(right))
    pos = 0
    block = 8192
    while pos + block <= n and left[pos : pos + block] == right[pos : pos + block]:
        pos += block
    while pos < n and left[pos] == right[pos]:
        pos += 1
    return pos


def extract(base: bytes, updated: bytes) -> bytes | None:
    if base == updated:
        return None
    # Java accepts different choices of runs. Reuse non-overlapping ends
    # and emit the literal middle only when the result beats a replacement.
    a, b = memoryview(base), memoryview(updated)
    front = _common(a, b)
    back = _common(a[front:][::-1], b[front:][::-1])
    middle = b[front : len(b) - back]
    prefix = bytearray([_DIFF])
    if front:
        prefix.extend((_EXTRACT, 0))
        prefix.extend(wire._packed_bytes(front))
    if middle:
        prefix.append(_APPEND)
        prefix.extend(wire._packed_bytes(len(middle)))
    suffix = bytearray()
    if back:
        suffix.append(_EXTRACT)
        suffix.extend(wire._packed_bytes(len(a) - back))
        suffix.extend(wire._packed_bytes(back))
    suffix.append(_END)
    if len(prefix) + len(middle) + len(suffix) >= len(updated):
        # The external marker cannot be mistaken for a delta format byte.
        return updated
    return b"".join((prefix, middle, suffix))


def apply(base: bytes, delta: bytes | bytearray | memoryview) -> bytes:
    if not isinstance(delta, (bytes, bytearray, memoryview)):
        raise TypeError("Expected a binary delta")
    if memoryview(delta).nbytes > wire._MAX_BYTES + 2:
        raise wire.LimitError("Delta byte limit exceeded")
    data = bytes(delta)
    if not data:
        raise wire.TruncatedError("Empty binary delta")
    if data[0] == _REPLACE:
        return data[1:]
    if data[0] != _DIFF:
        return data  # validated as a full frame by the caller
    if data[-1] != _END:
        raise wire.TruncatedError("Missing delta terminator")

    # Reserve the final terminator. No block may consume it as payload.
    reader = wire._Reader(data[1:-1], framed=False)
    result = bytearray()
    source = memoryview(base)
    while reader.pos < len(reader.data):
        reader.consume(0)
        op = reader.byte()
        if op not in (_EXTRACT, _APPEND):
            raise wire.PofError("Invalid delta operation or premature terminator")
        offset = reader.packed() if op == _EXTRACT else 0
        size = reader.packed()
        if size <= 0 or offset < 0:
            raise wire.PofError("Invalid delta range")
        if size > wire._MAX_BYTES + len(wire._MARKER) - len(result):
            raise wire.LimitError("Reconstructed POF byte limit exceeded")
        if op == _EXTRACT:
            if offset + size > len(source):
                raise wire.PofError("Delta range outside base")
            result.extend(source[offset : offset + size])
        else:
            result.extend(reader.take(size))
    return bytes(result)
