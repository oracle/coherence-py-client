# Copyright (c) 2026, Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Compare native requests, values and typed results with the CE-generated vectors."""

from pathlib import Path
from typing import Any

import pytest

from coherence import Extractors, Filters, PofFrame, ai
from coherence._pof import Int32, Int64, PofError, UnsupportedType
from coherence.cache_service_messages_v1_pb2 import ExecuteRequest, IndexRequest
from coherence.pof import PofContext
from coherence.serialization import PofSerializer
from tests.unit.test_pof_controls import factories, unpack

PATH = Path(__file__).parents[1] / "fixtures/pof/VectorFixtures.hex"
FRAMES = {k: bytes.fromhex(v) for k, v in (line.split() for line in PATH.read_text().splitlines())}


@pytest.mark.parametrize("context", [None, PofContext()])
def test_vectors(context: PofContext | None) -> None:
    serializer = PofSerializer(context)
    f = ai.FloatVector([1.0, -0.5, 0.0])
    b = ai.ByteVector(bytes([1, 128, 127]))
    bits = ai.BitVector("01807f00000000ff01")
    values = {
        "float": f,
        "byte": b,
        "bits": bits,
        "zeroBits": ai.BitVector("00"),
        "document": ai.DocumentChunk("example", {"page": Int32(7), "title": "abc"}, f),
        "plain": ai.DocumentChunk("plain"),
        "empty": ai.DocumentChunk(""),
    }
    for name, value in values.items():
        frame = FRAMES[name]
        assert serializer.serialize(value) == frame
        assert serializer.serialize(serializer.deserialize(frame)) == frame
        assert PofFrame(frame).data == frame
    assert serializer.deserialize(FRAMES["bits"]).bits == bits.bits
    assert serializer.deserialize(FRAMES["byte"]).array == b.array
    doc = serializer.deserialize(FRAMES["document"])
    assert doc.vector.array == f.array and doc.metadata == {"page": Int32(7), "title": "abc"}

    v0, v1 = factories(serializer)
    identity = Extractors.identity()
    for name, index in (("index", ai.BinaryQuantIndex("vector", 4)), ("identityIndex", ai.BinaryQuantIndex(identity))):
        for build in (v0.add_index_request, v0.remove_index_request):
            assert build(index).extractor == FRAMES[name]
        for build_v1 in (v1.add_index_request, v1.remove_index_request):
            assert unpack(build_v1(index), IndexRequest()).extractor == FRAMES[name]
    predicate = Filters.equals("text", "example")
    searches = {
        "cosine": ai.SimilaritySearch("vector", f, 2),
        "inner": ai.SimilaritySearch(identity, b, 25, ai.InnerProductDistance(), brute_force=True),
        "l2": ai.SimilaritySearch("vector", f, 3, ai.L2SquaredDistance(), Filters.always()),
        "bitSearch": ai.SimilaritySearch(identity, bits, 1),
        "alwaysBrute": ai.SimilaritySearch("vector", f, 2, filter=Filters.always(), brute_force=True),
        "filtered": ai.SimilaritySearch("vector", f, 2, filter=predicate, brute_force=True),
        "plainFilter": ai.SimilaritySearch("vector", f, 2, filter=predicate),
        "brute": ai.SimilaritySearch("vector", f, 2, brute_force=True),
    }
    for name, search in searches.items():
        assert v0.aggregate_request(search).aggregator == FRAMES[name], name
        assert unpack(v1.aggregate_request(search), ExecuteRequest()).agent == FRAMES[name], name

    rows = serializer.deserialize_result(FRAMES["results"])
    assert len(rows) == 3
    results = [
        ("zero", 0.0, Int32(1), "float"),
        ("fraction", 0.125, Int64(1), "document"),
        ("integral", 2.0, "s", "byte"),
    ]
    for actual, (name, score, key, kind) in zip(rows, results, strict=True):
        for row in (actual, serializer.deserialize_result(FRAMES[name])):
            assert isinstance(row, ai.QueryResult)
            assert (row.distance, row.key) == (score, key)
            assert serializer.serialize(row.value) == FRAMES[kind]
    null = serializer.deserialize_result(FRAMES["null"])
    assert (null.distance, null.key, null.value) == (-1.0, "s", None)
    assert set(FRAMES) == set(values) | set(searches) | {r[0] for r in results} | {
        "index",
        "identityIndex",
        "null",
        "results",
    }


@pytest.mark.parametrize("version", [0, 1])
def test_unsupported_controls(version: int) -> None:
    factory = factories(PofSerializer())[version]
    vector = ai.FloatVector([1.0])
    with pytest.raises(UnsupportedType):
        factory.put_request(vector, "value")
    for index in (ai.BinaryQuantIndex("v", 0), ai.HnswIndex("v", 1), ai.BinaryQuantIndex("x,y")):
        with pytest.raises(UnsupportedType):
            factory.add_index_request(index)
    for query in (
        ai.SimilaritySearch("v", vector, 0),
        ai.SimilaritySearch("v", vector, True),
        ai.SimilaritySearch("v", vector, 1, ai.DistanceAlgorithm()),
        ai.SimilaritySearch("v", vector, 1, filter=Filters.for_keys(Filters.always(), {"a"})),
        ai.SimilaritySearch("v", ai.ByteVector(b"x"), 1, ai.L2SquaredDistance()),
        ai.SimilaritySearch("v", ai.BitVector("00"), 1),
        ai.SimilaritySearch("v", ai.Vector(), 1),
    ):
        with pytest.raises(UnsupportedType):
            factory.aggregate_request(query)


@pytest.mark.parametrize(
    "value",
    [
        ai.FloatVector([]),
        ai.FloatVector([True]),
        ai.FloatVector([float("nan")]),
        ai.FloatVector([1e50]),
        ai.BitVector("xyz"),
        ai.ByteVector(b""),
        ai.DocumentChunk("x", vector=ai.ByteVector(b"1")),
    ],
)
def test_invalid_vector(value: Any) -> None:
    with pytest.raises(PofError):
        PofSerializer().serialize(value)


@pytest.mark.parametrize(
    "frame",
    [
        "15a70e0000584b013f800040",
        "15a70e0000584b017f80000040",
        "15a20e0000584b010040",
        "15a70e0000584b003f40",
        "15a40e0000410240",
        "15b70e010064014e00025b0040",
        "15a80e000064026440",
        "15a80e00004101014e0161026440",
        "15a80e0000410140",
    ],
)
def test_invalid_server_value(frame: str) -> None:
    with pytest.raises(PofError):
        PofSerializer().deserialize_result(bytes.fromhex(frame))
