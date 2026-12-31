# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Numeric aggregation on matching and converting services."""

import hashlib
import math
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import uuid4
from zipfile import ZipFile

import pytest

from coherence import Aggregators as A
from coherence import Extractors, Filters, Session
from coherence.comparator import ChainedComparator, ExtractorComparator, InverseComparator, SafeComparator
from coherence.pof import BigDecimal, BigInteger, Float32, Float64, Int32, Int64


def historical_double_max(core: Path) -> bool:
    # Java #256. Only this exact class starts at the smallest positive double.
    with ZipFile(core) as jar:
        digest = hashlib.sha256(jar.read("com/tangosol/util/aggregator/DoubleMax.class")).hexdigest()
    print(f"DoubleMax class {digest}")
    return digest == "9f661802f44e00a690eeca49901399f2244e3ee7e21a38834408d423935a1d50"


async def _maxima(cache: Any, historical: bool) -> None:
    identity = Extractors.identity()
    maximum = A.double_max(identity)
    for left, right, expected in [
        (-7.0, -2.5, -2.5),
        (-0.0, -0.0, -0.0),
        (-0.0, 0.0, 0.0),
        (-math.inf, -math.inf, -math.inf),
        (-math.inf, math.inf, math.inf),
        (math.nan, 1.0, math.nan),
    ]:
        await cache.put_all({"a": Float64(left), "b": Float64(right)})
        if historical and expected <= 0:
            expected = math.ulp(0.0)
        # Float64 equality distinguishes signed zero and handles NaN.
        assert await cache.aggregate(maximum) == Float64(expected)
    await cache.put_all({"a": Float64(-2.5), "b": Float64(1.0)})
    assert await cache.aggregate(A.group_by(identity, maximum)) == {
        Float64(-2.5): Float64(math.ulp(0.0) if historical else -2.5),
        Float64(1.0): Float64(1.0),
    }


async def _numbers(cache: Any, historical: bool) -> None:
    run = cache.aggregate
    identity = Extractors.identity()
    wide = 2**60
    await cache.put_all({"a": Int64(wide + 1), "b": Int64(wide), "c": Int64(-wide)})
    total = A.long_sum(identity)
    assert await run(total, keys={"a", "b"}) == Int64(2 * wide + 1)
    assert await run(A.priority(total), filter=Filters.greater(identity, Int64(0))) == Int64(2 * wide + 1)
    assert await run(A.long_min(identity)) == Int64(-wide)
    assert await run(A.long_max(identity)) == Int64(wide + 1)
    assert await run(total.and_then(A.double_sum(identity))) == [Int64(wide + 1), Float64(float(wide))]
    assert await run(A.sum(identity), keys={"a", "b"}) == Decimal(2 * wide)

    await cache.clear()
    await cache.put_all({"a": Int64(wide + 1), "b": Int64(wide + 1)})
    assert await run(A.group_by(identity, total)) == {Int64(wide + 1): Int64(2 * wide + 2)}
    await cache.put_all({"a": Int64(2**63 - 1), "b": Int32(1)})
    assert await run(total) == Int64(-(2**63))

    await cache.put_all({"a": Float64(-2.5), "b": Float32(1.0)})
    assert await run(total) == Int64(-1)
    assert await run(A.double_sum(identity)) == Float64(-1.5)
    assert await run(A.double_min(identity)) == Float64(-2.5)
    assert await run(A.double_max(identity)) == Float64(1.0)
    assert await run(A.double_average(identity)) == Float64(-0.75)
    await _maxima(cache, historical)


async def numeric_aggregates(session: Session, service: str, historical: bool) -> None:
    cache = await session.get_cache(f"{service}-numeric-{uuid4().hex}")
    identity = Extractors.identity()
    agents = [
        factory(identity)
        for factory in (A.long_sum, A.long_min, A.long_max, A.double_sum, A.double_min, A.double_max, A.double_average)
    ]
    if session.format == "json":
        for agent in agents:
            for control in (agent, A.priority(agent), A.group_by(identity, agent), A.count().and_then(agent)):
                with pytest.raises(TypeError, match="requires a POF session"):
                    await cache.aggregate(control)
        assert await cache.aggregate(A.count()) == 0
    else:
        for agent in agents:
            assert await cache.aggregate(agent) is None
        await cache.put("null", None)
        for agent in agents:
            assert await cache.aggregate(agent) is None
        await _numbers(cache, historical)
    await cache.destroy()
    print(f"verified numeric aggregates v{session._protocol_version} {session.format} to {service} old={historical}")


async def comparator_extrema(session: Session, service: str) -> None:
    cache = await session.get_cache(f"{service}-extrema-{uuid4().hex}")
    value = Extractors.identity()
    reverse = InverseComparator()
    least = A.min(value, comparator=reverse)
    greatest = A.max(value, comparator=reverse)
    run = cache.aggregate
    assert await run(least) is None
    await cache.put("null", None)
    assert await run(greatest) is None
    await cache.put_all({"a": "apple", "b": "pear"})
    assert await run(least) == "pear"
    assert await run(greatest) == "apple"
    assert await run(least, keys={"a"}) == "apple"
    assert await run(greatest, filter=Filters.never()) is None
    assert await run(A.priority(greatest)) == "apple"
    number = Int32 if session.format == "pof" else int
    assert await run(A.max("length()", reverse)) == number(4)
    assert await run(least.and_then(greatest)) == ["pear", "apple"]

    await cache.clear()
    await cache.put_all({"a": "a", "b": "bb", "c": "cc"})
    # The comparator sees the extracted strings. Resolve equal lengths in reverse lexical order.
    length = ExtractorComparator("length()")
    order = SafeComparator(ChainedComparator([length, reverse]), null_first=False)
    assert await run(A.max(value, order)) == "bb"
    assert await run(A.min(value, order)) == "a"
    assert await run(A.group_by("length()", greatest)) == {number(1): "a", number(2): "bb"}
    assert await run(A.max(value)) == "cc"
    await cache.destroy()
    print(f"verified comparator extrema v{session._protocol_version} {session.format} to {service}")


def _decimal(result: object, *expected: str) -> None:
    # Numeric equality alone would miss a change in scale.
    assert isinstance(result, Decimal) and result.as_tuple() in [Decimal(s).as_tuple() for s in expected], (
        result,
        expected,
    )


async def _decimal_values(cache: Any) -> None:
    value = Extractors.identity()
    least, greatest = A.decimal_min(value), A.decimal_max(value)
    total, average = A.sum(value), A.average(value)
    run = cache.aggregate
    pair = least.and_then(greatest)
    for agent in (least, greatest, total, average):
        assert await run(agent) is None
    await cache.put("null", None)
    assert await run(pair) == [None, None]
    assert await run(total.and_then(average)) == [None, None]

    large = BigDecimal(900719925474099300, 2)
    await cache.put_all({"a": large, "b": BigDecimal(1, 2)})
    assert await cache.get("a") == large
    _decimal(await run(A.priority(greatest)), "9007199254740993.00")
    _decimal(await run(least, keys={"a", "null"}), "9007199254740993.00")
    assert await run(greatest, filter=Filters.never()) is None
    minimum, maximum = await run(pair)
    _decimal(minimum, "0.01")
    _decimal(maximum, "9007199254740993.00")
    _decimal(await run(total), "9007199254740993.01")
    groups = await run(A.group_by(Extractors.key(), least))
    assert set(groups) == {"a", "b", "null"} and groups["null"] is None
    _decimal(groups["a"], "9007199254740993.00")
    _decimal(groups["b"], "0.01")

    await cache.clear()
    await cache.put_all({"a": BigDecimal(1, 0), "b": BigDecimal(0, 0), "c": BigDecimal(0, 0)})
    _decimal(await run(average), "0.33333333")
    await cache.put_all({"a": BigDecimal(120, 2), "b": BigDecimal(12, 1), "c": BigDecimal(-25, 1)})
    # Equal numeric values need not have identical scales. Member order can vary.
    _decimal(await run(greatest), "1.2", "1.20")
    _decimal(await run(least), "-2.5")
    _decimal(await run(least, keys={"a", "b"}), "1.2", "1.20")


async def _mixed_decimals(cache: Any) -> None:
    value = Extractors.identity()
    run = cache.aggregate
    wide = 2**60 + 1
    await cache.clear()
    await cache.put_all({"long": Int64(wide), "decimal": BigDecimal(125, 2), "double": Float64(-2.5)})
    _decimal(await run(A.decimal_min(value)), "-2.5")
    _decimal(await run(A.decimal_max(value)), str(wide - 1))
    assert await run(A.max(value), keys={"long"}) == Int64(wide)
    await cache.put("integer", BigInteger(wide))
    _decimal(await run(A.decimal_max(value)), str(wide))
    _decimal(await run(A.decimal_min(value), keys={"integer", "decimal"}), "1.25")


async def decimal_aggregates(session: Session, service: str) -> None:
    cache = await session.get_cache(f"{service}-decimal-{uuid4().hex}")
    try:
        if session.format == "json":
            identity = Extractors.identity()
            for agent in (A.decimal_min(identity), A.decimal_max(identity)):
                for control in (agent, A.priority(agent), A.group_by(identity, agent), A.count().and_then(agent)):
                    with pytest.raises(TypeError, match="requires a POF session"):
                        await cache.aggregate(control)
            await cache.put("a", 2)
            assert await cache.aggregate(A.count()) == 1
            _decimal(await cache.aggregate(A.sum(identity)), "2")
        else:
            await _decimal_values(cache)
            await _mixed_decimals(cache)
    finally:
        await cache.destroy()
    print(f"verified decimal aggregates v{session._protocol_version} {session.format} to {service}")
