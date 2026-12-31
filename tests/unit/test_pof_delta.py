# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""BinaryDeltaCompressor uses the full POF frame, including the external marker."""

from typing import Any

import pytest

from coherence import PofFrame
from coherence import _pof as wire
from coherence import pof


def frame(value: object) -> PofFrame:
    return PofFrame(wire.encode(value))


@pytest.mark.parametrize("size", [0, 1, 63, 64, 8191, 8192, 8193, 17000])
def test_changes_round_trip(size: int) -> None:
    text = "x" * size
    original = frame(text + "!" + text)
    for value in (text + "?" + text, text + "longer" + text, "first" + text, text, None):
        target = frame(value)
        patch = original.extract_delta(target)
        assert patch and len(patch) <= len(target.data)
        assert original.apply_delta(patch) == target
        assert target.apply_delta(target.extract_delta(original)) == original
        if value is None:
            assert patch == bytes.fromhex("1564")
        elif size > 64 and value == text + "?" + text:
            assert patch.startswith(b"\xf4") and len(patch) < 30
    assert original.extract_delta(original) is None
    assert original.apply_delta(None) is original


def test_explicit_replacement_and_repeated_noncontiguous_runs() -> None:
    old, new = frame("abc"), frame("cb!c")
    assert old.data.hex() == "154e03616263"
    assert old.apply_delta(new.data) == new
    assert old.apply_delta(b"\xf5" + new.data) == new
    # Copy marker and type, append the new length, then assemble c, b, !, c.
    patch = bytearray.fromhex("f4 010002 020104 010501 010401 020121 010501 03")
    changed = old.apply_delta(memoryview(patch))
    patch.clear()
    assert changed == new


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "f6",
        "f5",
        "f4",
        "f403",
        "f40003",
        "f40303",
        "f4010002",
        "f401000103",
        "f401400103",
        "f401004003",
        "f401000003",
        "f401060103",
        "f401010603",
        "f40100800003",
        "f4020003",
        "f402070103",
        "f402401503",
        "f402800003",
        "f40202150003",
        "f4020215640303",
        "f40100020300",
        "f515",
        "f5f51564",
        "156400",
        "155f01",
        "f40203155f0103",
    ],
)
def test_malformed_change(bad: str) -> None:
    with pytest.raises(pof.PofError):
        frame("abc").apply_delta(bytes.fromhex(bad))


def test_delta_arguments_and_graph_rejection() -> None:
    original = frame("hello")
    graph = pof.encode_graph(pof.GraphRecord(10020))
    wrong: Any = "hello"
    with pytest.raises(TypeError):
        original.apply_delta(wrong)
    with pytest.raises(TypeError):
        original.extract_delta(wrong)
    with pytest.raises(pof.UnsupportedType):
        graph.extract_delta(graph)
    with pytest.raises(pof.UnsupportedType):
        original.extract_delta(graph)
    with pytest.raises(pof.UnsupportedType):
        graph.apply_delta(None)
    for patch in (graph.data, b"\xf5" + graph.data, bytes((0xF4, 2, len(graph.data))) + graph.data + b"\x03"):
        with pytest.raises(pof.UnsupportedType):
            original.apply_delta(patch)


def test_operation_and_growth_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    base = frame("x" * 100)
    size = len(base.data)
    monkeypatch.setattr(wire, "_MAX_BYTES", size - 1)
    assert base.apply_delta(b"\xf5" + base.data) == base
    with pytest.raises(wire.LimitError):
        base.apply_delta(b"\xf5" + base.data + b"x")
    block = b"\x01\x00" + wire._packed_bytes(size)
    with pytest.raises(wire.LimitError, match="Reconstructed"):
        base.apply_delta(b"\xf4" + block * 2 + b"\x03")
    # Copy a valid scalar using three blocks. The result takes one item.
    three = b"\xf4\x01\x00\x01\x02\x01\x41\x02\x01\x01\x03"
    monkeypatch.setattr(wire, "_MAX_VALUES", 3)
    assert base.apply_delta(three) == frame(pof.Int32(1))
    monkeypatch.setattr(wire, "_MAX_VALUES", 2)
    with pytest.raises(wire.LimitError):
        base.apply_delta(three)


def test_reconstructed_frame_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    base = frame(None)
    target = frame([[None]])
    patch = bytes((0xF4, 2, len(target.data))) + target.data + b"\x03"
    monkeypatch.setattr(wire, "_MAX_DEPTH", 1)
    with pytest.raises(wire.LimitError):
        base.apply_delta(patch)
    monkeypatch.setattr(wire, "_MAX_DEPTH", 2)
    monkeypatch.setattr(wire, "_MAX_VALUES", 2)
    with pytest.raises(wire.LimitError):
        base.apply_delta(patch)
