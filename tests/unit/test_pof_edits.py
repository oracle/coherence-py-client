# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Use opaque frames only. No application bindings participate in these edits."""

from typing import Any

import pytest

from coherence import PofFrame
from coherence import _pof as wire
from coherence import pof
from tests import pof_evolution, pof_hierarchy, pof_nested_edits, pof_opaque, pof_uniform
from tests.pof_frames import account_frames


def frame(value: object) -> PofFrame:
    return PofFrame(wire.encode(value))


def record(*fields: tuple[int, object]) -> PofFrame:
    return frame(pof.UserType(10001, 3, ((1, pof.UserType(10003, 4, fields)), (7, pof.Int64(43)))))


def test_nested_edit_ownership_and_explicit_null() -> None:
    first = (0, pof.Compact(pof.Int32(1)))
    last = (0x7FFFFFFE, False)
    original = record(first, last)
    assert original.property([1, 0]) == frame(first[1])
    assert original.property([1, last[0]]) == frame(False)
    assert original.property([1, 1000]) is None
    data = bytearray.fromhex("154201")
    added = original.with_property([1, 1000], PofFrame(data))
    data.clear()
    assert added == record(first, (1000, pof.Int64(1)), last)
    assert added.property((1, 1000)) == frame(pof.Int64(1))
    assert added.property((1, 1000)) != frame(pof.Int32(1))
    explicit = added.with_property([1, 1000], frame(None))
    assert explicit == record(first, (1000, None), last)
    assert explicit.property([1, 1000]) == frame(None)
    assert explicit.with_property([1, 1000], None) == original
    assert original.with_property([1, 1000], None) == original
    assert original.property([1, 1000]) is None


def test_insert_first_middle_last_and_preserve_float_bits() -> None:
    # A signaling NaN can change if a sibling is decoded and re-serialized.
    raw = bytes.fromhex("15919c010304447f80012340")
    first = PofFrame(raw).with_property(0, frame(False))
    last = first.with_property(wire._MAX_INDEX, frame("end"))
    mid = last.with_property(5, frame(pof.Int64(0)))
    assert mid.property(4) == PofFrame(bytes.fromhex("15447f800123"))
    assert mid.property(5) == frame(pof.Int64(0))
    assert mid.property(wire._MAX_INDEX) == frame("end")
    assert mid.with_property(0, None).with_property(5, None).with_property(wire._MAX_INDEX, None).data == raw
    assert record().with_property([1, 2], frame(None)) == record((2, None))


@pytest.mark.parametrize("path", [[], [1] * 65, -1, True, 0x7FFFFFFF, b"\0", "0", [1, False], [7, 0], [2, 0]])
def test_invalid_paths(path: Any) -> None:
    source = record()
    explicit_null = frame(None)
    with pytest.raises(ValueError):
        source.property(path)
    with pytest.raises(ValueError):
        source.with_property(path, explicit_null)
    with pytest.raises(ValueError):
        source.with_property(path, None)


@pytest.mark.parametrize("parent", [None, "x", {}, pof.Binary(b"x"), pof.UserType(79, 0, ())])
def test_non_indexable_parent(parent: object) -> None:
    source = record((0, parent))
    explicit_null = frame(None)
    with pytest.raises(pof.UnsupportedType):
        source.property([1, 0, 0])
    with pytest.raises(pof.UnsupportedType):
        source.with_property([1, 0, 0], explicit_null)


def test_only_complete_reference_free_frames() -> None:
    source = record()
    raw: Any = b"\x15\x64"
    with pytest.raises(TypeError):
        source.with_property(0, raw)
    for invalid in ("155e0164", "155f01", "15919c0103005f0140"):
        malformed = bytes.fromhex(invalid)
        with pytest.raises(pof.UnsupportedType):
            PofFrame(malformed)


def test_combined_byte_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    source = record()
    value = frame("new")
    changed = source.with_property(1000, value)
    maximum = len(changed.data) - 1
    monkeypatch.setattr(wire, "_MAX_BYTES", maximum)
    assert source.with_property(1000, value) == changed
    monkeypatch.setattr(wire, "_MAX_BYTES", maximum - 1)
    with pytest.raises(wire.LimitError):
        source.with_property(1000, value)


def test_combined_item_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wire, "_MAX_VALUES", 6)
    source = record()
    assert source.with_property([1, 0], frame([None, None])) == record((0, [None, None]))
    value = frame([None, None, None])
    with pytest.raises(wire.LimitError):
        source.with_property([1, 0], value)


def test_combined_depth_limit() -> None:
    path = [0] * wire._MAX_DEPTH
    source = frame(None)
    for _ in path:
        source = PofFrame(bytes.fromhex("15919c010300") + source.data[1:] + b"\x40")
    assert source.property(path) == frame(None)
    changed = source.with_property(path, frame(True))
    assert changed.property(path) == frame(True)
    replacement = frame([None])
    with pytest.raises(wire.LimitError):
        source.with_property(path, replacement)


def test_shared_java_frames() -> None:
    first, second = account_frames()
    assert first.property(2) == second.property(2)
    for original in pof_evolution.future_records().values():
        pof_evolution.edit_future_record(original)
    assert len(pof_uniform.edited_accounts()) == 22
    assert len(pof_hierarchy.edits()) == 3


def test_nested_java_edit_and_restoration() -> None:
    edited, original = pof_nested_edits.edits()
    row = PofFrame(bytes.fromhex(edited))
    assert row.property([1, 1, 1, 1]) == frame(pof.Int64(2**53 + 1))
    assert row.property([1, 1, 2, 2]) is None
    assert row.property([1, 1, 2, 7]) == frame("updated")
    assert row.property([1, 1, 9]) == PofFrame(bytes.fromhex(original)).property([1, 1, 9])


@pytest.mark.parametrize(
    "value,old,new,expected",
    [
        (["a", None], None, True, ["a", True]),
        (pof.ObjectArray((None, "b")), "b", None, pof.ObjectArray((None, None))),
        (b"\x00\xff", pof.Octet(255), pof.Octet(64), b"\x00\x40"),
        (pof.BooleanArray((True, False)), False, True, pof.BooleanArray((True, True))),
        (pof.Int16Array((0, 1)), pof.Int16(1), pof.Int16(-32768), pof.Int16Array((0, -32768))),
        (pof.Int32Array((0, 1)), pof.Int32(1), pof.Int32(128), pof.Int32Array((0, 128))),
        (pof.Int64Array((0, 1)), pof.Int64(1), pof.Int64(-(2**63)), pof.Int64Array((0, -(2**63)))),
        (pof.Float32Array((1.0, 2.0)), pof.Float32(2.0), pof.Float32(3.5), pof.Float32Array((1.0, 3.5))),
        (pof.Float64Array((1.0, 0.0)), pof.Float64(0.0), pof.Float64(-0.0), pof.Float64Array((1.0, -0.0))),
        (pof.CharArray((0xD800, 65)), pof.Char("A"), pof.Char("€"), pof.CharArray((0xD800, 8364))),
        (pof.ObjectArray(("", "A"), str), "A", "π", pof.ObjectArray(("", "π"), str)),
        (pof.UniformCollection(str, ("a", "b")), "b", "", pof.UniformCollection(str, ("a", ""))),
    ],
)
def test_dense_slot(value: object, old: object, new: object, expected: object) -> None:
    original = frame(value)
    assert original.property(1) == frame(old)
    edited = original.with_property(1, frame(new))
    assert edited == frame(expected)
    assert edited.with_property(1, frame(old)) == original
    with pytest.raises(pof.PofError):
        original.with_property(1, None)
    with pytest.raises(pof.PofError):
        original.with_property(2, frame(old))


@pytest.mark.parametrize("name", ["uniform-record", "array", "sparse"])
def test_uniform_record_navigation(name: str) -> None:
    source = PofFrame(pof_opaque.frames()[name])
    index = 10 if name == "sparse" else 1
    slot = source.property((3, index))
    assert slot == frame(pof.UserType(10012, 0, ((0, "B"),)))
    changed = source.with_property((3, index, 0), frame("larger"))
    assert changed.property((3, index, 0)) == frame("larger")
    assert changed.with_property((3, index), slot) == source
    other = frame(pof.UserType(10013, 0, ()))
    with pytest.raises(pof.PofError):
        source.with_property((3, index), other)
    if name == "sparse":
        assert source.with_property([3, 6], slot).with_property([3, 6], None) == source


@pytest.mark.parametrize("name", ["uniform-decimal", "amounts"])
def test_uniform_decimal_width(name: str) -> None:
    source = PofFrame(pof_opaque.frames()[name])
    assert source.property([3, 1]) == frame(pof.BigDecimal(-350, 2, 128))
    value = frame(pof.BigDecimal(1, 3, 128))
    assert source.with_property([3, 1], value).property([3, 1]) == value
    with pytest.raises(pof.PofError):
        source.with_property([3, 1], frame(pof.BigDecimal(1, 3, 64)))


def test_sparse_holes_and_tagged_null() -> None:
    tail = (170, pof.UserType(10021, 7, ((3, "unknown"),)))
    original = frame([pof.SparseArray(200, ((1, False), tail))])
    for i in (0, 123, 199):
        assert original.property([0, i]) is None
        assert original.with_property([0, i], None) == original
        inserted = original.with_property([0, i], frame(None))
        assert inserted.property([0, i]) == frame(None)
        assert inserted.property([0, 170, 3]) == frame("unknown")
        assert inserted.with_property([0, i], None) == original
    assert original.with_property([0, 170], None) == frame([pof.SparseArray(200, ((1, False),))])
    for path in ([0, 200], [0, 2, 0], [0, 201]):
        with pytest.raises(pof.PofError):
            original.with_property(path, frame("bad"))


def test_invalid_slots_and_replacements() -> None:
    graph = pof.encode_graph(pof.GraphRecord(10020))
    source = frame([pof.Int64Array((1,)), pof.SparseArray(1, (), pof.Int64), pof.CharArray((0xDC00,)), []])
    for path in ([0, 0, 0], [1, 0, 0], [1, 1], [2, 0], [3, 0]):
        with pytest.raises(pof.PofError):
            source.property(path)
        with pytest.raises(pof.PofError):
            source.with_property(path, frame(None))
    for i in (0, 1):
        for replacement in (frame(None), frame(pof.Int32(1)), frame(pof.Compact(pof.Int32(1))), graph):
            with pytest.raises(pof.PofError):
                source.with_property([i, 0], replacement)
    with pytest.raises(pof.PofError):
        source.with_property(1, graph)


def test_combined_sequence_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wire, "_MAX_VALUES", 6)
    source = frame([bytes(1000), None])
    assert source.with_property([0, 999], frame(pof.Octet(7))).property([0, 999]) == frame(pof.Octet(7))
    assert source.with_property(1, frame(pof.SparseArray(3, ()))).property([1, 2]) is None
    with pytest.raises(wire.LimitError):
        source.with_property(1, frame(pof.SparseArray(4, ())))
    monkeypatch.setattr(wire, "_MAX_DEPTH", 2)
    with pytest.raises(wire.LimitError):
        source.with_property(1, frame([[None]]))
    monkeypatch.setattr(wire, "_MAX_BYTES", len(source.data))
    with pytest.raises(wire.LimitError):
        source.with_property(1, frame("longer"))
