# Copyright (c) 2026, Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Exercise native vector searches on matching and converting CE services."""

from typing import Any
from uuid import uuid4

import grpc

from coherence import Extractors, Filters, Session
from coherence._pof import Int32, Int64
from coherence.ai import (
    BinaryQuantIndex,
    BitVector,
    ByteVector,
    CosineDistance,
    DocumentChunk,
    FloatVector,
    InnerProductDistance,
    L2SquaredDistance,
    QueryResult,
    SimilaritySearch,
)
from coherence.serialization import PofSerializer


async def vector_controls(session: Session, service: str) -> None:
    serializer = PofSerializer()
    identity = Extractors.identity()
    a, b = Int32(1), Int64(1)
    x = FloatVector([1.0, 0.0, 0.0])
    y = FloatVector([0.0, 1.0, 0.0])
    first = DocumentChunk("one", {"page": Int32(1)}, x)
    second = DocumentChunk("two", vector=y)
    for extractor, query, left, right in (
        (identity, x, x, y),
        (identity, ByteVector(b"\x01\x00"), ByteVector(b"\x01\x00"), ByteVector(b"\x00\x01")),
        (identity, BitVector("01"), BitVector("01"), BitVector("02")),
        (Extractors.extract("vector"), x, first, second),
    ):
        cache = await session.get_cache(f"{service}-{uuid4().hex}")
        expected = {a: left, b: right}
        await cache.put_all(expected)
        for key, value in expected.items():
            assert serializer.serialize(await cache.get(key)) == serializer.serialize(value)

        def check(rows: Any, scores: list[float]) -> None:
            assert all(isinstance(row, QueryResult) for row in rows)
            assert [row.key for row in rows] == [a, b]
            assert [row.distance for row in rows] == scores
            for row in rows:
                assert serializer.serialize(row.value) == serializer.serialize(expected[row.key])

        for algorithm, score in ((CosineDistance(), 1.0), (InnerProductDistance(), 1.0), (L2SquaredDistance(), 2.0)):
            if isinstance(query, ByteVector) and isinstance(algorithm, L2SquaredDistance):
                continue  # Rejected during request construction, covered in test_pof_vectors.
            search = SimilaritySearch(extractor, query, 2, algorithm, brute_force=True)
            check(await cache.aggregate(search), [0.0, score])

        if isinstance(left, DocumentChunk):
            filtered = SimilaritySearch(extractor, query, 2, filter=Filters.equals("text", "two"), brute_force=True)
            rows = await cache.aggregate(filtered)
            assert [(row.key, row.distance) for row in rows] == [(b, 1.0)]
            index = BinaryQuantIndex(extractor)
            await cache.add_index(index)
            try:
                # A two-document smoke test, not an assertion about general ANN recall.
                check(await cache.aggregate(SimilaritySearch(extractor, query, 2)), [0.0, 1.0])
            finally:
                await cache.remove_index(index)
            try:
                await cache.aggregate(SimilaritySearch(extractor, FloatVector([1.0]), 1, brute_force=True))
            except Exception as error:
                if session._protocol_version == 0:
                    assert isinstance(error, grpc.aio.AioRpcError) and error.code() == grpc.StatusCode.INTERNAL
                else:
                    assert type(error) is Exception and str(error)
            else:
                raise AssertionError("Unequal vector dimensions were accepted")
            check(await cache.aggregate(SimilaritySearch(extractor, query, 2)), [0.0, 1.0])
    print(f"verified POF vector search and index on v{session._protocol_version} {service}")
