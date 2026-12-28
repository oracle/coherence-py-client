# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

import math
from datetime import date
from decimal import Decimal

import pytest

from coherence import _pof as pof


@pytest.mark.parametrize(
    ("value", "body"),
    [
        (None, "64"),
        (False, "4a00"),
        (True, "4a01"),
        (pof.Int16(-32768), "40ffff03"),
        (pof.Int32(1), "4101"),
        (pof.Int32(-65), "41c001"),
        (pof.Int32(63), "413f"),
        (pof.Int32(64), "418001"),
        (pof.Int64(1), "4201"),
        (pof.Int64(-(2**63)), "42ffffffffffffffffff01"),
        (pof.Int64(2**63 - 1), "42bfffffffffffffffff01"),
        (pof.Float32(1.5), "443fc00000"),
        (pof.Float64(-2.25), "45c002000000000000"),
        (pof.Octet(255), "4bff"),
        ("", "4e00"),
        ("a\0🌍", "4e066100f09f8c8d"),
        (b"", "584b00"),
        (pof.Binary(b""), "4c00"),
        (b"\x00\xff", "584b0200ff"),
        (pof.Binary(b"\x00\xff"), "4c0200ff"),
        (pof.Int32Array((-1, 0, 64)), "58410340008001"),
        ([], "5500"),
        ({}, "5b00"),
        ([None, True, pof.Int32(1)], "5503644a014101"),
        (pof.UserType(21, 0, ((0, False), (1, pof.UserType(52, 0, ())))), "1500004a000134004040"),
    ],
)
def test_raw_and_external_roots(value: object, body: str) -> None:
    raw = bytes.fromhex(body)
    framed = b"\x15" + raw
    assert pof.encode_raw(value) == raw
    assert pof.encode(value) == framed
    assert pof.decode_raw(raw) == value
    assert pof.decode(framed) == value
    for length in range(len(framed)):
        with pytest.raises(pof.PofError):
            pof.decode(framed[:length])


def test_absence_is_not_a_serialized_null() -> None:
    with pytest.raises(pof.FramingError):
        pof.decode(b"")
    assert pof.decode(b"\x15\x64") is None
    assert pof.decode(b"\x15\x4e\x00") == ""


def test_key_identity_and_exact_long() -> None:
    keys = [True, pof.Int16(1), pof.Int32(1), pof.Int64(1), pof.Float32(1.0), pof.Float64(1.0)]
    original = {key: str(i) for i, key in enumerate(keys)}
    assert len(original) == len(keys)
    assert pof.decode(pof.encode(original)) == original
    key = pof.UserType(10001, 0, ((0, "west"), (1, pof.Int64(2**53 + 1))))
    assert pof.decode(pof.encode(key)) == key


@pytest.mark.parametrize("width", [pof.Float32, pof.Float64])
def test_floating_key_identity(width: type[pof.Float32] | type[pof.Float64]) -> None:
    keys = {width(0.0): "positive", width(-0.0): "negative", width(float("nan")): "nan"}
    assert len(keys) == 3
    assert pof.decode(pof.encode(keys)) == keys
    assert keys[width(float("nan"))] == "nan"


def test_float32_uses_wire_precision_for_map_keys() -> None:
    first, second = pof.Float32(16777216.0), pof.Float32(16777217.0)
    assert first == second
    assert second.value == 16777216.0
    assert pof.decode(pof.encode({first: False, second: True})) == {first: True}


def test_packed_signed_boundaries() -> None:
    for bits, wrapper in ((16, pof.Int16), (32, pof.Int32), (64, pof.Int64)):
        for shift in range(6, bits, 7):
            for number in (2**shift - 1, 2**shift, -(2**shift), -(2**shift) - 1):
                if -(2 ** (bits - 1)) <= number < 2 ** (bits - 1):
                    value = wrapper(number)
                    assert pof.decode_raw(pof.encode_raw(value)) == value
        for invalid in (-(2 ** (bits - 1)) - 1, 2 ** (bits - 1), True):
            with pytest.raises(pof.PofError):
                pof.encode(wrapper(invalid))


def test_compact_values() -> None:
    for n in range(-1, 23):
        data = bytes([0x69 + n])
        assert pof.decode_raw(data) == pof.Compact(pof.Int32(n))
        assert pof.encode_raw(pof.Compact(pof.Int32(n))) == data
    for code, value in [(0x60, False), (0x61, True), (0x62, ""), (0x63, [])]:
        assert pof.decode_raw(bytes([code])) == pof.Compact(value)
        assert pof.encode_raw(pof.Compact(value)) == bytes([code])
    for code in (0x65, 0x66, 0x67):
        data = bytes([code])
        assert pof.encode_raw(pof.decode_raw(data)) == data


def test_floating_point_width_and_overflow() -> None:
    assert pof.decode(pof.encode(pof.Float32(16777217.0))) == pof.Float32(16777216.0)
    assert pof.decode(pof.encode(pof.Float64(16777217.0))) == pof.Float64(16777217.0)
    assert pof.encode_raw(pof.Float64(-0.0)).hex() == "458000000000000000"
    assert pof.decode_raw(b"\x65") == pof.Compact(pof.Float64(math.inf))
    with pytest.raises(pof.PofError):
        pof.encode(pof.Float32(1e100))


@pytest.mark.parametrize(
    ("data", "error"),
    [
        ("4101", pof.FramingError),
        ("15154101", pof.FramingError),
        ("1515", pof.TruncatedError),
        ("151500", pof.TruncatedError),
        ("15014040", pof.PofError),
        ("15", pof.TruncatedError),
        ("1541", pof.TruncatedError),
        ("154e0241", pof.TruncatedError),
        ("1544ff", pof.TruncatedError),
        ("154e01ff", pof.PofError),
        ("154e40", pof.PofError),
        ("154a02", pof.PofError),
        ("156400", pof.PofError),
        ("15418000", pof.PofError),
        ("15418080808010", pof.PofError),
        ("154280808080808080808080", pof.PofError),
        ("155540", pof.PofError),
        ("155501", pof.TruncatedError),
        ("155b0264646464", pof.PofError),
        ("155b01550064", pof.UnsupportedType),
        ("1501000064006440", pof.PofError),
        ("1501000064", pof.TruncatedError),
        ("155e0064", pof.UnsupportedType),
        ("155f00", pof.UnsupportedType),
        ("15584300", pof.UnsupportedType),  # BigInteger is not a Java primitive array element
        ("1547", pof.UnsupportedType),
        ("154f", pof.UnsupportedType),
    ],
)
def test_invalid_payloads(data: str, error: type[Exception]) -> None:
    with pytest.raises(error):
        pof.decode(bytes.fromhex(data))


@pytest.mark.parametrize("value", [1, 1.0, Decimal("1.5"), date(2026, 1, 1), object()])
def test_unsupported_inputs(value: object) -> None:
    with pytest.raises(pof.UnsupportedType):
        pof.encode(value)


def test_invalid_writer_values() -> None:
    for value in (pof.Octet(256), pof.UserType(-1, 0, ()), pof.UserType(1, 0, ((1, True), (0, None))), "\ud800"):
        with pytest.raises(pof.PofError):
            pof.encode(value)


def test_limits_apply_to_whole_tree(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pof, "_MAX_VALUES", 4)
    assert pof.decode_raw(pof.encode_raw([[None], []])) == [[None], []]
    with pytest.raises(pof.LimitError):
        pof.encode_raw([[None], [None]])
    with pytest.raises(pof.LimitError):
        pof.decode_raw(bytes.fromhex("5502550164550164"))
    for raw in ("55bfffffff0f", "5bbfffffff0f", "5841bfffffff0f", "4ebfffffff0f"):
        with pytest.raises(pof.LimitError):
            pof.decode_raw(bytes.fromhex(raw))


def test_byte_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pof, "_MAX_BYTES", 4)
    assert pof.decode(pof.encode("ab")) == "ab"
    with pytest.raises(pof.LimitError):
        pof.encode("🌍")
    with pytest.raises(pof.LimitError):
        pof.decode_raw(b"\x4e\x03abc")


def test_nesting_and_cycles_are_bounded() -> None:
    cyclic: list[object] = []
    cyclic.append(cyclic)
    with pytest.raises(pof.LimitError):
        pof.encode(cyclic)
    with pytest.raises(pof.LimitError):
        pof.decode_raw(b"\x55\x01" * (pof._MAX_DEPTH + 1) + b"\x64")
