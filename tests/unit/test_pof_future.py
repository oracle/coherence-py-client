# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Opaque roots and unread fields share one bounded structural reader."""

import pytest

from coherence import PofFrame
from coherence import _pof as wire
from coherence.pof import PofError, UnsupportedType
from coherence.serialization import PofSerializer
from tests.pof_evolution import edit_future_record, future_records
from tests.pof_types import NewAccount, new_context

RECORDS = future_records()
# Account v3 with three known properties, followed by a fourth property index.
PREFIX = bytes.fromhex("15929c0103004e0341646101422a024e0345555203")


@pytest.mark.parametrize("name", RECORDS)
def test_edit_future_record(name: str) -> None:
    original = RECORDS[name]
    edit_future_record(original)
    # Every possible cut inside the unknown value must fail, including sparse terminators.
    for end in range(len(PREFIX), len(original)):
        with pytest.raises(PofError):
            PofFrame(original[:end])


def packed(*numbers: int) -> bytes:
    writer = wire._Writer()
    for n in numbers:
        writer.packed(n, 128)
    return bytes(writer.data)


@pytest.mark.parametrize(
    "value",
    [
        packed(-16, 2000, 2, 29),
        packed(-17, 0, -11),
        packed(-18, 23, 59, 60, 0, 0),  # leap second
        packed(-18, 0, 0, 0, 999, 2, -3, 30),
        packed(-20, 1969, 12, 31, 23, 59, 59, -999999999, 1),
        packed(-19, 0, -5, 2, 987654321),
        packed(-21, -1, 23, 59, 59, 999999999),
        packed(-4, -(2**127)),
        packed(-4, 2**127 - 1),
        packed(-25, -11, 0),  # empty boolean[]
        packed(-25, -1, 2, -32768, 32767),
        packed(-25, -3, 2, -(2**63), 2**63 - 1),
        bytes.fromhex("5844017fa01234"),  # retain signaling NaN bits
        bytes.fromhex("5845018000000000000000"),  # negative zero
        # Java char[] is a sequence of UTF-16 code units, even when unpaired.
        bytes.fromhex("584d09007fc280dfbfe0a080efbfbfeda0b4edb49eeda080"),
    ],
)
def test_typed_and_opaque(value: bytes) -> None:
    frame = b"\x15" + value
    assert bytes(PofFrame(frame)) == frame
    codec = PofSerializer()
    assert codec.serialize(codec.deserialize(frame)) == frame
    edit_future_record(PREFIX + value + b"\x40")


@pytest.mark.parametrize(
    "value",
    [
        packed(-26, 0, -1),
        packed(-26, 9, 2, -4, -1, 8, -26, 1, 0, -37, -1, -1),
    ],
)
def test_forward_only(value: bytes) -> None:
    frame = b"\x15" + value
    assert bytes(PofFrame(frame)) == frame
    with pytest.raises(UnsupportedType):
        PofSerializer().deserialize(frame)
    edit_future_record(PREFIX + value + b"\x40")


@pytest.mark.parametrize(
    "value",
    [
        b"\x43" + b"\x80" * 18 + b"\x04",  # int128 overflow
        b"\x43\x80\x00",  # redundant group
        b"\x58\x42\x01\x80\x00",  # nonminimal long
        packed(-25, -11, 1, 2),
        packed(-25, -1, 1, -32769),
        packed(-25, -5, -1),
        bytes.fromhex("584d01c080"),  # overlong UTF-8
        bytes.fromhex("584d01f09f8e9e"),  # a four-byte scalar cannot be a single char
        packed(-16, 1900, 2, 29),
        packed(-16, 2026, 13, 1),
        packed(-16, 2026, 4, 31),
        packed(-17, 0, -12),
        packed(-18, 24, 0, 0, 0, 0),
        packed(-18, 0, 60, 0, 0, 0),
        packed(-18, 23, 59, 60, 1, 0),
        packed(-18, 0, 0, 0, -1000000000, 0),
        packed(-20, 2000, 1, 1, 0, 0, 0, 1000, 0),
        packed(-18, 0, 0, 0, 0, 3),
        packed(-18, 0, 0, 0, 0, 2, -24, 0),
        packed(-18, 0, 0, 0, 0, 2, 1, 60),
        packed(-19, -1, -2, 0, 0),
        packed(-21, -1, -1, 0, 0, 0),
        packed(-26, -1, -1),
        packed(-26, 1, 1, -37, -1),
        packed(-26, 2, 0, -37, 0, -37, -1),
        packed(-26, 2, 1, -37, 0, -37, -1),
        packed(-26, 1, 0, -37),  # missing terminator
    ],
)
def test_invalid_root_and_suffix(value: bytes) -> None:
    with pytest.raises(PofError):
        PofFrame(b"\x15" + value)
    with pytest.raises(PofError):
        PofSerializer(new_context()).deserialize(PREFIX + value + b"\x40")


@pytest.mark.parametrize("value", [packed(-25, -3, 3, 1, 2, 3), packed(-26, 3, 2, -37, -1)])
def test_container_limits(monkeypatch: pytest.MonkeyPatch, value: bytes) -> None:
    serializer = PofSerializer(new_context())
    frame = PREFIX + value + b"\x40"
    # Account, three fields, container and three slots, including sparse holes.
    monkeypatch.setattr(wire, "_MAX_VALUES", 8)
    obj: NewAccount = serializer.deserialize(frame)
    assert serializer.serialize(obj) == frame
    for name, limit in (("_MAX_VALUES", 7), ("_MAX_DEPTH", 1), ("_MAX_BYTES", len(frame) - 2)):
        with monkeypatch.context() as limits:
            limits.setattr(wire, name, limit)
            with pytest.raises(wire.LimitError):
                serializer.deserialize(frame)
            with pytest.raises(wire.LimitError):
                serializer.serialize(obj)
    with pytest.raises(wire.LimitError):
        PofFrame(b"\x15" + packed(-26, 2**31 - 1, -1))
