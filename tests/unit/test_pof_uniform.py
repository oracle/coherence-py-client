# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Uniform types share a declaration without losing count or width."""

import pytest

from coherence import _pof as wire
from coherence import pof
from coherence.serialization import PofSerializer
from tests.pof_types import NewAccount, new_context
from tests.pof_uniform import VALUES, edited_accounts, frames

FRAMES = frames()


@pytest.mark.parametrize("case", FRAMES)
def test_uniform_java_frames(case: str) -> None:
    data = FRAMES[case]
    value = VALUES[case]
    assert bytes(pof.PofFrame(data)) == data
    for codec in (PofSerializer(), PofSerializer(pof.PofContext())):
        assert codec.serialize(value) == data
        assert codec.deserialize(data) == value
        for n in range(len(data)):
            with pytest.raises(pof.PofError):
                codec.deserialize(data[:n])
        with pytest.raises(pof.UnsupportedType):
            codec.serialize_key(value)
        with pytest.raises(pof.UnsupportedType):
            codec.deserialize_key(data)


def test_uniform_evolution_and_registration() -> None:
    assert len(edited_accounts()) == len(VALUES) == len(FRAMES)
    codec = PofSerializer(new_context())
    obj = pof.UniformMap(str, (("key", NewAccount("EUR", 42, "Ada")), ("empty", None)))
    frame = codec.serialize(obj)
    assert codec.deserialize(frame) == obj
    assert bytes(pof.PofFrame(frame)) == frame
    with pytest.raises(pof.UnsupportedType, match="10002"):
        PofSerializer(pof.PofContext()).deserialize(frame)


@pytest.mark.parametrize(
    "value",
    [
        pof.UniformCollection(bool, (1,)),
        pof.UniformCollection(str, (None,)),
        pof.SparseArray(1, ((0, None),), str),
        pof.UniformMap(str, (("name", None),), str),
        pof.UniformMap(str, (("id", pof.Int32(1)),), pof.Int64),
        pof.ObjectArray((pof.Char("a"),), str),
    ],
)
def test_no_silent_type_change(value: object) -> None:
    with pytest.raises(pof.PofError, match="declared uniform type"):
        PofSerializer().serialize(value)


def test_uniform_declarations() -> None:
    codec = PofSerializer()
    assert codec.serialize(pof.UniformCollection(str, ())) != codec.serialize(pof.UniformCollection(pof.Int64, ()))
    with pytest.raises(pof.UnsupportedType):
        pof.UniformCollection(int, ())
    with pytest.raises(pof.UnsupportedType):
        pof.ObjectArray((), pof.Int32)
    with pytest.raises(pof.PofError):
        pof.UniformMap(str, ((1, "wrong key"),))
    with pytest.raises(pof.PofError, match="Duplicate"):
        pof.UniformMap(str, (("a", 1), ("a", 2)))


@pytest.mark.parametrize(
    "data",
    [
        "15564040",  # negative length
        "15564a0102",  # invalid uniform boolean
        "15564e0140",  # negative string length
        "15560100",  # user-type descriptor even with zero elements
        "155a4e01010040",  # index at the logical length
        "155a4e020000000040",  # repeated index
        "155c4e02016164016164",  # duplicate map key
        "155d4e41020000",  # missing pair
        "155d4e6400",  # null as a type
        "155843010000",  # trailing data
    ],
)
def test_malformed_containers(data: str) -> None:
    frame = bytes.fromhex(data)
    with pytest.raises(pof.PofError):
        pof.PofFrame(frame)
    with pytest.raises(pof.PofError):
        PofSerializer().deserialize(frame)


@pytest.mark.parametrize("case,count", [("strings", 3), ("sparse", 18), ("map", 4), ("keys", 6), ("bigArray", 2)])
def test_uniform_limits(monkeypatch: pytest.MonkeyPatch, case: str, count: int) -> None:
    codec = PofSerializer()
    frame = FRAMES[case]
    value = VALUES[case]
    monkeypatch.setattr(wire, "_MAX_VALUES", count + 1)
    assert codec.deserialize(frame) == value
    for attr, bound in (("_MAX_VALUES", count), ("_MAX_BYTES", len(frame) - 2), ("_MAX_DEPTH", 0)):
        with monkeypatch.context() as limits:
            limits.setattr(wire, attr, bound)
            with pytest.raises(wire.LimitError):
                codec.serialize(value)
            with pytest.raises(wire.LimitError):
                codec.deserialize(frame)


def test_plain_scalar_subclass_compatibility() -> None:
    class Name(str):
        pass

    assert PofSerializer().serialize(Name("Ada")) == PofSerializer().serialize("Ada")
    with pytest.raises(pof.PofError):
        PofSerializer().serialize(pof.UniformCollection(str, (Name("Ada"),)))
