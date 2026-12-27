# Copyright (c) 2026, Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Classic CE vector layouts from coherence-pof-config.xml and VectorFixtures.java."""

from __future__ import annotations

import base64
import binascii
import math
import struct
from typing import Any

from . import _pof as wire
from . import ai
from .extractor import ChainedExtractor, Extractors, IdentityExtractor, UniversalExtractor
from .filter import AlwaysFilter, Filter, InKeySetFilter, MapEventFilter, NeverFilter, PresentFilter

_DISTANCES: dict[type[Any], int] = {ai.CosineDistance: 927, ai.InnerProductDistance: 928, ai.L2SquaredDistance: 929}
_VECTORS = (ai.FloatVector, ai.ByteVector, ai.BitVector)


def _size(n: int) -> None:
    if not 0 < n <= wire._MAX_VALUES:
        raise wire.PofError("POF vector requires a nonempty, bounded array")


def _document(text: object, vector: object, metadata: object) -> None:
    if type(text) is not str or (vector is not None and type(vector) is not ai.FloatVector):
        raise wire.UnsupportedType("Expected document text and an optional FloatVector")
    if not isinstance(metadata, dict) or any(type(k) is not str for k in metadata):
        raise wire.UnsupportedType("Expected document metadata with string keys")


def value_record(value: Any) -> wire.UserType:
    if type(value) is ai.FloatVector:
        if type(value.array) is not list:
            raise wire.UnsupportedType("Expected a list of floats")
        _size(len(value.array))
        if any(type(x) not in (float, int) for x in value.array):
            raise wire.UnsupportedType("Invalid FloatVector component")
        try:
            data = struct.pack(f">{len(value.array)}f", *value.array)
        except (OverflowError, struct.error) as error:
            raise wire.PofError("FloatVector component out of range") from error
        if not all(math.isfinite(x) for x in value.array):
            raise wire.PofError("Non-finite FloatVector")
        return wire.UserType(935, 0, ((0, wire._RawArray(data, 4)),))
    if type(value) is ai.ByteVector:
        if not isinstance(value.array, str) or len(value.array) > 4 * ((wire._MAX_VALUES + 2) // 3):
            raise wire.PofError("Invalid ByteVector length")
        try:
            array = base64.b64decode(value.array, validate=True)
        except (ValueError, TypeError) as error:
            raise wire.PofError("Invalid ByteVector") from error
        _size(len(array))
        return wire.UserType(932, 0, ((0, array),))
    if type(value) is ai.BitVector:
        if not isinstance(value.bits, str) or len(value.bits) > 16 * wire._MAX_VALUES + 2:
            raise wire.PofError("Invalid BitVector length")
        try:
            raw = binascii.unhexlify(value.bits.removeprefix("0x"))
        except (ValueError, TypeError, AttributeError) as error:
            raise wire.PofError("Invalid BitVector") from error
        # BitSet.valueOf(byte[]) is little-endian and drops trailing zero words.
        # writeLongArray(raw=true) emits each remaining word in big-endian order.
        raw = raw.rstrip(b"\0")
        raw += bytes(-len(raw) % 8)
        words = b"".join(raw[i : i + 8][::-1] for i in range(0, len(raw), 8))
        return wire.UserType(930, 0, ((0, wire._RawArray(words, 8)),))
    if type(value) is ai.DocumentChunk:
        _document(value.text, value.vector, value.metadata)
        if value.dataVersion or value.binFuture is not None:
            raise wire.UnsupportedType("Unsupported DocumentChunk version or future data")
        return wire.UserType(951, 0, ((0, value.vector), (1, value.text), (2, dict(value.metadata))))
    raise wire.UnsupportedType(f"Unregistered POF class {type(value).__name__}")


def read_value(record: wire.UserType) -> object:
    fields = dict(record.properties)
    if record.version or fields.keys() != ({0, 1, 2} if record.type_id == 951 else {0}):
        raise wire.PofError("Invalid POF vector or document layout")
    array = fields[0]
    if record.type_id == 951:
        _document(fields[1], array, fields[2])
        return ai.DocumentChunk(fields[1], fields[2], array)  # type: ignore[arg-type]
    if record.type_id == 932 and isinstance(array, bytes):
        _size(len(array))
        return ai.ByteVector(array)
    if not isinstance(array, wire._RawArray):
        raise wire.PofError("Invalid POF vector array")
    data = array.data
    if record.type_id == 930:
        raw = b"".join(data[i : i + 8][::-1] for i in range(0, len(data), 8))
        return ai.BitVector(raw.rstrip(b"\0").hex())
    _size(len(data) // 4)
    numbers = [x for (x,) in struct.iter_unpack(">f", data)]
    if not all(map(math.isfinite, numbers)):
        raise wire.PofError("Non-finite FloatVector")
    return ai.FloatVector(numbers)


def control(value: Any) -> wire.UserType:
    extractor = getattr(value, "extractor", None)
    if type(extractor) is str:
        extractor = Extractors.extract(extractor)
    if type(extractor) not in (IdentityExtractor, UniversalExtractor, ChainedExtractor):
        raise wire.UnsupportedType("Expected a single vector extractor")
    if type(value) is ai.BinaryQuantIndex:
        factor = value.oversamplingFactor
        if value.dataVersion or value.binFuture is not None or type(factor) is not int or not 1 <= factor < 2**31:
            raise wire.UnsupportedType("Invalid BinaryQuantIndex options")
        amount = wire.Int32(factor)
        return wire.UserType(
            937,
            0,
            (
                (0, extractor),
                (1, wire.Compact(amount) if factor <= 22 and type(extractor) is not IdentityExtractor else amount),
            ),
        )
    if type(value.vector) not in _VECTORS or type(value.algorithm) not in _DISTANCES:
        raise wire.UnsupportedType("Unsupported similarity vector or distance algorithm")
    # CE 15.1.1-0-6 computes byte differences XOR 2, reversing even
    # two orthogonal results. v0 does not negotiate a server version.
    if type(value.vector) is ai.ByteVector and type(value.algorithm) is ai.L2SquaredDistance:
        raise wire.UnsupportedType("ByteVector with L2SquaredDistance is unsafe on CE 15.1.1-0-6")
    if type(value.vector) is ai.BitVector and (
        not isinstance(value.vector.bits, str) or not value.vector.bits.removeprefix("0x").strip("0")
    ):
        raise wire.UnsupportedType("Empty BitVector has no searchable dimensions")
    if type(value.maxResults) is not int or not 1 <= value.maxResults < 2**31 or type(value.bruteForce) is not bool:
        raise wire.UnsupportedType("Invalid SimilaritySearch options")
    if value.filter is not None and (
        not isinstance(value.filter, Filter) or isinstance(value.filter, (InKeySetFilter, MapEventFilter))
    ):
        raise wire.UnsupportedType("Expected a similarity filter")
    # Java writeObject preserves null. An empty portable object leaves the
    # next primitive uncompressed, including false (as for an identity index).
    fields: list[object] = [extractor, value.vector, value.algorithm, wire.Int32(value.maxResults), value.filter]
    if type(value.filter) in (AlwaysFilter, NeverFilter, PresentFilter):
        fields.append(value.bruteForce)
    elif value.bruteForce:
        fields.append(wire.Compact(True))
    return wire.UserType(925, 0, tuple(enumerate(fields)))


def result(record: wire.UserType) -> ai.QueryResult:
    fields = dict(record.properties)
    if record.version or fields.keys() not in ({0, 2}, {0, 1, 2}):
        raise wire.PofError("Invalid POF query result layout")
    score = fields.get(1, wire.Float64(0.0))
    if isinstance(score, wire.Compact) and isinstance(score.value, wire.Int32):
        distance = float(score.value.value)
    elif isinstance(score, wire.Float64) and math.isfinite(score.value):
        distance = score.value
    else:
        raise wire.PofError("Invalid POF query distance")
    return ai.QueryResult(distance, fields[0], fields[2])
