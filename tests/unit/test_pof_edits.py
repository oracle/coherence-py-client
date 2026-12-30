# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Use opaque frames only. No application bindings participate in these edits."""

from typing import Any

import pytest

from coherence import PofFrame
from coherence import _pof as wire
from coherence import pof
from tests import pof_evolution, pof_hierarchy, pof_uniform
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


@pytest.mark.parametrize("parent", [None, "x", [], pof.ObjectArray((None,)), pof.UserType(79, 0, ())])
def test_non_record_parent(parent: object) -> None:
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
