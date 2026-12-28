# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Typed Java arrays and signed int128 keep their element and key identities."""

from dataclasses import dataclass

import pytest

from coherence import _pof as wire
from coherence import pof
from coherence.serialization import PofSerializer
from tests.pof_arrays import VALUES, frames

FRAMES = frames()


@pytest.mark.parametrize("name", VALUES)
def test_java_typed_values(name: str) -> None:
    for codec in (PofSerializer(), PofSerializer(pof.PofContext())):
        value = VALUES[name]
        data = FRAMES[name]
        assert codec.serialize(value) == data
        assert codec.deserialize(data) == value
        assert codec.serialize(codec.deserialize(data)) == data
        assert codec.deserialize(codec.serialize([value, None])) == [value, None]
        if isinstance(value, pof.BigInteger):
            assert codec.deserialize_key(data) == value
        else:
            with pytest.raises(pof.UnsupportedType):
                codec.serialize_key(value)
            with pytest.raises(pof.UnsupportedType):
                codec.deserialize_key(data)
        for end in range(len(data)):
            with pytest.raises(pof.PofError):
                codec.deserialize(data[:end])


def test_big_integer_key_identity() -> None:
    codec = PofSerializer()
    keys = [pof.Int32(1), pof.Int64(1), pof.BigInteger(1)]
    assert len(set(keys)) == 3
    frames = codec.serialize_keys(keys)
    assert frames == [bytes.fromhex(h) for h in ("154101", "154201", "154301")]
    assert [codec.deserialize_key(f) for f in frames] == keys
    with pytest.raises(pof.UnsupportedType):
        codec.serialize(2**80)


def test_user_fields() -> None:
    @dataclass
    class Fields:
        values: pof.Int64Array | None
        amount: pof.BigInteger | None

    def read(reader: pof.PofReader) -> Fields:
        return Fields(reader.read_object(0, pof.Int64Array), reader.read_object(1, pof.BigInteger))

    def write(writer: pof.PofWriter, fields: Fields) -> None:
        writer.write_object(0, fields.values, pof.Int64Array)
        writer.write_object(1, fields.amount, pof.BigInteger)

    codec = PofSerializer(pof.PofContext().register(10007, Fields, read=read, write=write))
    empty = Fields(pof.Int64Array(()), pof.BigInteger(0))
    for obj in [Fields(None, None), empty]:
        assert codec.deserialize(codec.serialize(obj)) == obj
    assert codec.serialize(empty).endswith(bytes.fromhex("0058420001430040"))


def test_float_array_precision() -> None:
    assert pof.Float32Array((16777217.0,)).values == (16777216.0,)
    assert pof.Float64Array((16777217.0,)).values == (16777217.0,)
    assert pof.Float32Array((0.0,)) != pof.Float32Array((-0.0,))
    codec = PofSerializer()
    canonical = pof.Float64Array((float("nan"),))
    assert codec.serialize(canonical) == bytes.fromhex("155845017ff8000000000000")
    payload = bytes.fromhex("155845017ff8000000000042")
    decoded: pof.Float64Array = codec.deserialize(payload)
    assert decoded != canonical
    assert codec.serialize(decoded) == payload
    with pytest.raises(pof.PofError, match="range"):
        pof.Float32Array((1e100,))


@pytest.mark.parametrize("value", [-(2**127) - 1, 2**127, True])
def test_invalid_int128(value: int) -> None:
    with pytest.raises(pof.PofError, match="128"):
        PofSerializer().serialize(pof.BigInteger(value))


def test_invalid_elements() -> None:
    codec = PofSerializer()
    for array in [
        pof.CharArray((-1,)),
        pof.CharArray((65536,)),
        pof.Int16Array((32768,)),
        pof.Int64Array((2**63,)),
        pof.Int16Array((True,)),
    ]:
        with pytest.raises(pof.PofError):
            codec.serialize(array)
    with pytest.raises(pof.PofError, match="boolean"):
        pof.BooleanArray((1,))  # type: ignore[arg-type]
    with pytest.raises(pof.PofError, match="floating"):
        pof.Float64Array((1,))
    with pytest.raises(pof.PofError, match="tuple"):
        pof.CharArray([65])  # type: ignore[arg-type]


def test_combined_array_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    codec = PofSerializer()
    value = [pof.Float32Array((0.0, -0.0)), pof.Int64Array((1,))]
    data = codec.serialize(value)
    monkeypatch.setattr(wire, "_MAX_VALUES", 6)
    assert codec.deserialize(data) == value
    for name, limit in (("_MAX_VALUES", 5), ("_MAX_DEPTH", 1), ("_MAX_BYTES", len(data) - 2)):
        with monkeypatch.context() as limits:
            limits.setattr(wire, name, limit)
            with pytest.raises(wire.LimitError):
                codec.deserialize(data)
            with pytest.raises(wire.LimitError):
                codec.serialize(value)
