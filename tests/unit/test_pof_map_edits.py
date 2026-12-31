# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Map keys are frames. Neither Python hashability nor general value conversion decides identity."""

from typing import Any

import pytest

from coherence import PofFrame
from coherence import _pof as wire
from coherence import pof
from tests import pof_map_deltas, pof_opaque


def frame(value: object) -> PofFrame:
    return PofFrame(wire.encode(value))


def test_java_map_edits_and_deltas() -> None:
    assert len(pof_map_deltas.deltas()) == 3


def test_tagged_identity_and_order() -> None:
    keys = [
        pof.Int32(1),
        pof.Int64(1),
        pof.Compact(pof.Int32(1)),
        True,
        "1",
        pof.Float64(-0.0),
        pof.Float64(0.0),
        pof.BigDecimal(10, 1),
        pof.BigDecimal(100, 2),
        pof.UserType(10001, 1, ()),
        pof.UserType(10001, 2, ()),
        None,
    ]
    pairs = {k: pof.Int32(i) for i, k in enumerate(keys)}
    values = frame(pairs)
    for i, key in enumerate(keys):
        target = frame(key)
        assert values.map_value(target) == frame(pof.Int32(i))
        assert values.with_map_value(target, frame(None)) == frame({**pairs, key: None})
        assert values.without_map_key(target) == frame({k: v for k, v in pairs.items() if k != key})
        with pytest.raises(pof.PofError):
            values.insert_map_value(target, frame(None))
    missing = frame(pof.Int16(1))
    assert values.map_value(missing) is None
    assert values.without_map_key(missing) is values
    with pytest.raises(pof.PofError):
        values.with_map_value(missing, frame(True))


def test_unhashable_record_key_and_nested_map() -> None:
    key = frame(pof.UserType(10001, 3, ((0, ["east", None]), (9, "unknown"))))
    other = key.with_property([0, 0], frame("west"))
    parent = frame([pof.UserType(10001, 3, ((0, {}), (9, "unknown")))])
    empty = parent.property([0, 0])
    assert empty is not None
    added = empty.insert_map_value(key, frame("A")).insert_map_value(other, frame("B"))
    updated = parent.with_property([0, 0], added.with_map_value(other, frame(None)))
    nested = updated.property([0, 0])
    assert nested is not None and nested.map_value(key) == frame("A")
    assert nested.map_value(other) == frame(None)
    assert updated.with_property([0, 0], nested.without_map_key(key).without_map_key(other)) == parent
    with pytest.raises(pof.PofError, match="Duplicate"):
        PofFrame(bytes.fromhex("155b02") + (key.data[1:] + b"\x64") * 2)


@pytest.mark.parametrize("declared", [None, pof.Int64])
def test_uniform_declarations(declared: type | None) -> None:
    first = ("first", pof.Int64(1))
    source = frame(pof.UniformMap(str, (first,), declared))
    key = frame("extra")
    value = frame(pof.Int64(2))
    added = source.insert_map_value(key, value)
    assert added == frame(pof.UniformMap(str, (first, ("extra", pof.Int64(2))), declared))
    assert added.map_value(key) == value
    assert added.without_map_key(key) == source
    assert added.with_map_value(key, frame(pof.Int64(-42))).map_value(key) == frame(pof.Int64(-42))
    for invalid in (frame(pof.Int64(1)), frame(None), frame(pof.Compact(""))):
        with pytest.raises(pof.PofError):
            source.map_value(invalid)
        with pytest.raises(pof.PofError):
            source.insert_map_value(invalid, value)
        with pytest.raises(pof.PofError):
            added.without_map_key(invalid)
    for replacement in (frame(pof.Int32(2)), frame(pof.Compact(pof.Int32(2))), frame(None)):
        if declared:
            with pytest.raises(pof.PofError):
                added.with_map_value(key, replacement)
            with pytest.raises(pof.PofError):
                source.insert_map_value(key, replacement)
        else:
            assert source.insert_map_value(key, replacement).map_value(key) == replacement


def test_uniform_application_key_decimal_value() -> None:
    source = PofFrame(pof_opaque.frames()["mapping"]).property(3)
    assert source is not None
    key = frame(pof.UserType(10012, 0, ((0, "B"),)))
    amount = frame(pof.BigDecimal(125, 2, 128))
    assert source.map_value(key) == amount
    assert source.without_map_key(key).insert_map_value(key, amount) == source
    v2 = frame(pof.UserType(10012, 2, ((0, "B"),)))
    assert source.map_value(v2) is None
    assert source.insert_map_value(v2, amount).without_map_key(v2) == source
    with pytest.raises(pof.PofError):
        source.with_map_value(key, frame(pof.BigDecimal(125, 2, 64)))
    with pytest.raises(pof.PofError):
        source.insert_map_value(frame(pof.UserType(10013, 0, ())), amount)


def test_count_expands_and_shrinks_without_reencoding_siblings() -> None:
    entries = {pof.Int32(i): None for i in range(63)}
    source = frame(entries)
    key = frame(pof.Int64(1))
    added = source.insert_map_value(key, frame("x"))
    assert added == frame({**entries, pof.Int64(1): "x"})
    assert added.without_map_key(key) == source
    # Retain a signaling NaN bit pattern even though typed decoding would canonicalize it.
    raw = PofFrame(bytes.fromhex("155b024100447f800123410164"))
    changed = raw.with_map_value(frame(pof.Int32(1)), frame("longer"))
    assert changed.map_value(frame(pof.Int32(0))) == PofFrame(bytes.fromhex("15447f800123"))
    assert changed.with_map_value(frame(pof.Int32(1)), frame(None)) == raw


@pytest.mark.parametrize("data", ["155b02410164410164", "155c4e02016164016164", "155d41420201020103"])
def test_duplicate_key_encodings_rejected_on_admission(data: str) -> None:
    with pytest.raises(pof.PofError, match="Duplicate"):
        PofFrame(bytes.fromhex(data))


def test_map_arguments() -> None:
    key, value, source = frame("key"), frame(None), frame({"key": None})
    bad: Any = None
    with pytest.raises(TypeError):
        source.with_map_value(key, bad)
    with pytest.raises(TypeError):
        source.map_value(bad)
    graph = pof.encode_graph(pof.GraphRecord(10020))
    for other in (graph, key, value, frame([])):
        with pytest.raises(pof.UnsupportedType):
            other.map_value(key)
    with pytest.raises(pof.UnsupportedType):
        source.map_value(graph)
    with pytest.raises(pof.UnsupportedType):
        source.with_map_value(key, graph)
    with pytest.raises(pof.UnsupportedType):
        source.insert_map_value(value, graph)


def test_combined_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    key, value, source = frame("k"), frame([None, None]), frame({})
    added = source.insert_map_value(key, value)
    monkeypatch.setattr(wire, "_MAX_BYTES", len(added.data) - 2)
    with pytest.raises(wire.LimitError):
        source.insert_map_value(key, value)
    monkeypatch.setattr(wire, "_MAX_BYTES", len(added.data) - 1)
    monkeypatch.setattr(wire, "_MAX_VALUES", 5)
    assert source.insert_map_value(key, value) == added
    base = source.insert_map_value(key, frame(None))
    monkeypatch.setattr(wire, "_MAX_VALUES", 4)
    with pytest.raises(wire.LimitError):
        base.with_map_value(key, value)
    monkeypatch.setattr(wire, "_MAX_DEPTH", 1)
    with pytest.raises(wire.LimitError):
        source.insert_map_value(key, frame([None]))
