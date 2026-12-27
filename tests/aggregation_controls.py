# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Live aggregation checks on matching and converting services."""

from decimal import Decimal
from uuid import uuid4

from coherence import Aggregators as A
from coherence import Extractors, Filters, Session
from coherence._pof import Int32, Int64
from tests.pof_types import NewAccount


async def aggregation_controls(session: Session, service: str) -> None:
    cache = await session.get_cache(f"{service}-{uuid4().hex}")
    identity = Extractors.identity()
    run = cache.aggregate
    for builder in (A.min, A.max, A.sum, A.average):
        assert await run(builder(identity)) is None
    assert await run(A.distinct(identity)) == []
    assert await run(A.reduce(identity)) == {}
    assert await run(A.top(2)) == []
    assert await run(A.group_by(identity, A.count())) == {}
    assert await run(A.count().and_then(A.sum(identity))) == [Int32(0), None]

    await cache.put("null", None)
    assert await run(A.group_by(identity, A.count())) == {None: Int32(1)}
    assert await run(A.reduce(identity)) == {"null": None}
    assert await run(A.distinct(identity)) == []
    assert await run(A.sum(identity)) is None
    await cache.clear()
    scores = {"a": Int64(1), "b": Int64(2), "c": Int64(2)}
    await cache.put_all(scores)
    assert await run(A.min(identity)) == Int64(1)
    assert await run(A.max(identity)) == Int64(2)
    assert await run(A.sum(identity), keys={"a", "b"}) == Decimal(3)
    assert await run(A.average(identity)) == Decimal("1.66666667")
    assert set(await run(A.distinct(identity))) == set(scores.values())
    assert await run(A.top(2)) == [Int64(2), Int64(2)]
    assert await run(A.reduce(identity)) == scores
    assert await run(A.group_by(identity, A.count(), Filters.greater(identity, Int32(1)))) == {Int64(2): Int32(2)}
    assert await run(A.priority(A.sum(identity)), filter=Filters.greater(identity, Int64(1))) == Decimal(4)
    assert await run(A.count().and_then(A.sum(identity))) == [Int32(3), Decimal(5)]

    await cache.clear()
    ada = NewAccount("EUR", 42, "Ada")
    bob = NewAccount("EUR", 10, "Bob")
    await cache.put_all({Int32(1): ada, Int64(1): bob})
    assert await run(A.reduce("owner")) == {Int32(1): "Ada", Int64(1): "Bob"}
    assert await run(A.top(1).order_by("balance").ascending) == [bob]
    assert await run(A.top(2).extract("balance")) == [Int64(42), Int64(10)]
    assert await run(A.group_by("currency", A.count().and_then(A.sum("balance")))) == {"EUR": [Int32(2), Decimal(52)]}
    await cache.clear()
    await cache.put_all({"a": Int64(2**60 + 1), "b": Int64(2**60)})
    # Java's ensureBigDecimal converts Long via doubleValue(). Even when
    # the input is exact, the resulting server sum can lose the low bit.
    assert await run(A.max(identity)) == Int64(2**60 + 1)
    assert await run(A.sum(identity)) == Decimal(2**61)
    print(f"PASS aggregate controls v{session._protocol_version} {service}")
