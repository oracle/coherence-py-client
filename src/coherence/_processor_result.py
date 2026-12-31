# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Validate composite rows against the processor submitted for this operation."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Callable

from . import _pof as wire
from .processor import CompositeProcessor, ConditionalProcessor, PriorityProcessor
from .serialization import MAGIC_BYTE, PofSerializer, Serializer


@dataclass(frozen=True)
class _Shape:
    children: tuple[_Shape | None, ...]
    optional: bool


def _shape(agent: object, depth: int = 0, optional: bool = False) -> _Shape | None:
    if depth > wire._MAX_DEPTH:
        raise ValueError("Processor nesting limit exceeded")
    if isinstance(agent, PriorityProcessor):
        return _shape(agent.processor, depth + 1, optional)
    if isinstance(agent, ConditionalProcessor):
        return _shape(agent.processor, depth + 1, True)
    if isinstance(agent, CompositeProcessor):
        return _Shape(tuple(_shape(child, depth + 1) for child in agent.processors), optional)
    return None


def _json(shape: _Shape, value: object) -> None:
    if shape.optional and value is None:
        return
    if not isinstance(value, list) or len(value) != len(shape.children):
        raise ValueError("Invalid composite processor result")
    for child, result in zip(shape.children, value):
        if child is not None:
            _json(child, result)


def _pof(shape: _Shape, reader: wire._FrameReader, depth: int) -> None:
    reader.consume(depth)
    tag = reader.packed()
    if shape.optional and tag == wire._NULL:
        return
    if tag != wire._ARRAY or reader.count() != len(shape.children):
        raise ValueError("Invalid composite processor result")
    for child in shape.children:
        if child is None:
            reader.read(depth + 1)
        else:
            _pof(child, reader, depth + 1)


def processor_decoder(agent: object, codec: Serializer) -> Callable[[bytes], Any]:
    """Capture the expected shape before dispatch. Leave application leaf results to the codec."""
    shape = _shape(agent)
    if shape is None:
        return codec.deserialize_result

    def decode(frame: bytes) -> Any:
        if not frame:
            if shape.optional:
                return None
            raise ValueError("Missing composite processor result")
        if isinstance(codec, PofSerializer):
            reader = wire._FrameReader(frame, framed=True)
            _pof(shape, reader, 0)
            if reader.pos != len(frame):
                raise ValueError("Trailing bytes in composite processor result")
        else:
            _json(shape, json.loads(frame[len(MAGIC_BYTE) :]))
        return codec.deserialize_result(frame)

    return decode
