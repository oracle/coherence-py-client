# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Reference-enabled PortableObject graphs from Go #251's Java controls."""

from pathlib import Path
from typing import Any

import pytest

from coherence import PofFrame
from coherence import _pof as wire
from coherence import pof
from coherence.pof import GraphRecord, PofError, decode_graph, encode_graph
from coherence.serialization import JSONSerializer, PofSerializer, _FrameSerializer

FIXTURES = Path(__file__).parents[1] / "fixtures/pof/ReferenceFixtures.hex"


def node(name: str) -> GraphRecord:
    return GraphRecord(10020, fields={0: name, 1: None, 2: None})


@pytest.mark.parametrize("line", FIXTURES.read_text().splitlines(), ids=lambda s: s.split()[0])
def test_java_reference_fixtures(line: str) -> None:
    case, data = line.split()
    root, child = node("root"), node("child")
    root.fields[1] = root if case == "self" else child
    root.fields[2] = node("child") if case == "distinct" else child
    if case == "back":
        child.fields[2] = root

    encoded = _FrameSerializer(PofSerializer())
    buf = bytearray.fromhex(data)
    frame = encoded.deserialize(buf)
    buf.clear()
    assert encoded.serialize(frame).hex() == data
    assert encode_graph(root) == frame
    restored = decode_graph(frame)
    assert encode_graph(restored) == frame
    left, right = restored.fields[1], restored.fields[2]
    assert isinstance(left, GraphRecord) and isinstance(right, GraphRecord)
    assert (left is right) == (case in ("back", "shared"))
    assert (left is restored) == (case == "self")
    assert (left.fields[2] is restored) == (case == "back")
    right.fields[0] = "edited"
    assert left.fields[0] == {"distinct": "child", "self": "root"}.get(case, "edited")
    assert encode_graph(decode_graph(frame)) == frame
    assert encode_graph(restored) != frame


def test_references_in_containers_and_versions() -> None:
    root = GraphRecord(10020, 3)
    nested = GraphRecord(10021, 7, {3: pof.Int64(1), 4: root})
    root.fields.update({1: [nested], 3: pof.ObjectArray((root, nested)), 10: {"key": nested}})
    frame = encode_graph(root)
    result = decode_graph(frame)
    items, array, mapping = result.fields.values()
    assert isinstance(items, list) and isinstance(array, pof.ObjectArray) and isinstance(mapping, dict)
    assert result.version == 3 and items[0].version == 7
    assert array.values[0] is result is items[0].fields[4]
    assert array.values[1] is items[0] is mapping["key"]
    assert encode_graph(result) == frame


@pytest.mark.parametrize(
    "payload",
    [
        "5f01",
        "5e",
        "5e0064",
        "5e0164",
        "5e015e01a49c010040",
        "5e02a49c010040",
        "5e01a49c0100005f0240",
        "5e01a49c0100005f0040",
        "5e01a49c0100005f4040",
        "5e01a49c0100005e01a49c01004040",
        "5e01a49c0100005e03a49c01004040",
        "5e01a49c010000a49c01004040",
        "5e01a49c01004040",
        "5e01a49c014040",
        "5e01a49c01000064006440",
        "5e01010040",
        "5e8100a49c010040",
        "5e01a49c0100005f81808080800840",
        "5e01a49c0100005f",
        "55015e01a49c010040",
    ],
)
def test_invalid_graphs(payload: str) -> None:
    # No earlier frame's IDs are visible, even during structural forwarding.
    encode_graph(GraphRecord(10020, fields={0: node("other")}))
    with pytest.raises(PofError):
        PofFrame(bytes.fromhex("15" + payload))


def test_graphs_are_explicit_and_isolated() -> None:
    root = node("root")
    root.fields[1] = root
    frame = encode_graph(root)
    plain = PofFrame(bytes.fromhex("15a49c010040"))

    def forbidden(*args: Any) -> Any:
        pytest.fail("application class callback invoked")

    context = pof.PofContext().register(10020, BoundRecord, read=forbidden, write=forbidden)
    with pytest.raises(PofError):
        context.register(10021, GraphRecord, read=forbidden, write=forbidden)
    for codec in (PofSerializer(), PofSerializer(context)):
        for read in (codec.deserialize, codec.deserialize_result, codec.deserialize_key):
            with pytest.raises(PofError):
                read(frame.data)
        for write in (codec.serialize, codec.serialize_key):
            with pytest.raises(PofError):
                write(root)
    with pytest.raises(TypeError):
        JSONSerializer().serialize(root)
    with pytest.raises(PofError):
        decode_graph(plain)
    with pytest.raises(PofError):
        frame.property(0)
    with pytest.raises(PofError):
        frame.with_property(0, None)
    with pytest.raises(PofError):
        plain.with_property(0, frame)
    with pytest.raises(PofError):
        encode_graph(GraphRecord(10020, fields={1: pof.UserType(10001, 0, ())}))


class BoundRecord:
    pass


@pytest.mark.parametrize("bad", [None, True, 999, 2**31])
def test_invalid_graph_record(bad: Any) -> None:
    with pytest.raises(PofError):
        GraphRecord(bad)
    with pytest.raises(PofError):
        encode_graph(bad)
    for fields in ({-1: None}, {2: None, 1: None}, {2**31 - 1: None}, {True: None}):
        with pytest.raises(PofError):
            encode_graph(GraphRecord(10020, fields=fields))


@pytest.mark.parametrize("limit,bound", [("_MAX_DEPTH", 2), ("_MAX_VALUES", 4), ("_MAX_BYTES", 0)])
def test_graph_budgets(monkeypatch: pytest.MonkeyPatch, limit: str, bound: int) -> None:
    root = GraphRecord(10020)
    root.fields[0] = GraphRecord(10021, fields={0: root})
    root.fields[1] = root
    frame = encode_graph(root)
    if limit == "_MAX_BYTES":
        bound = len(frame.data) - 1
    monkeypatch.setattr(wire, limit, bound)
    assert encode_graph(decode_graph(frame)) == frame
    monkeypatch.setattr(wire, limit, bound - 1)
    with pytest.raises(wire.LimitError):
        encode_graph(root)
    with pytest.raises(wire.LimitError):
        decode_graph(frame)
    with pytest.raises(wire.LimitError):
        PofFrame(frame.data)
