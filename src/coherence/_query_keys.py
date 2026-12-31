# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.
"""Extract an outer key restriction from owned, already validated request bytes."""

from __future__ import annotations

import json

from . import _pof as wire
from ._aggregate_result import _json_frame, _Number
from .serialization import Serializer, _key_object


def query_keys(codec: Serializer, frame: bytes) -> tuple[bytes, ...] | None:
    if not frame:
        return None
    if codec.format == "json":
        node = json.loads(frame[1:], object_pairs_hook=_key_object, parse_int=_Number, parse_float=_Number)
        if not isinstance(node, dict) or node.get("@class", "").removeprefix("util.") != "filter.InKeySetFilter":
            return None
        keys = node.get("keys")
        if not isinstance(keys, list) or any(key is None for key in keys):
            raise ValueError("Invalid restricted query keys")
        frames = tuple(_json_frame(key, key=True) for key in keys)
    else:
        reader = wire._FrameReader(frame, framed=True)
        if reader.packed() != 72:
            return None
        if reader.packed() != 0:
            raise ValueError("Unknown restricted query version")
        encoded: list[bytes] | None = None
        for index, _ in reader.property_indexes():
            if index != 1:
                reader.read(1)
                continue
            if reader.packed() not in (wire._COLLECTION, wire._ARRAY):
                raise ValueError("Invalid restricted query key collection")
            encoded = []
            for _ in range(reader.count()):
                start = reader.pos
                reader.read(2)
                encoded.append(wire._MARKER + frame[start : reader.pos])
        if encoded is None or reader.pos != len(frame):
            raise ValueError("Missing restricted query keys")
        frames = tuple(encoded)
    identities = [codec._key_identity(key) for key in frames]
    if len(set(identities)) != len(identities):
        raise ValueError("Duplicate restricted query key")
    return frames
