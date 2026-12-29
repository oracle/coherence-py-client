# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Compare real request fields and result frames with AggregationFixtures.java."""

from decimal import Decimal, localcontext
from pathlib import Path

import pytest

from coherence import Aggregators as A
from coherence import Extractors, Filters
from coherence._pof import BigDecimal, Int32, Int64, ObjectArray, PofError, UnsupportedType
from coherence.aggregator import Schedule, Timeout
from coherence.cache_service_messages_v1_pb2 import ExecuteRequest
from coherence.serialization import PofSerializer
from tests.unit.test_pof_controls import factories, unpack


def test_java_aggregations() -> None:
    path = Path(__file__).parents[1] / "fixtures/pof/AggregationFixtures.hex"
    frames = {name: bytes.fromhex(data) for name, data in (line.split() for line in path.read_text().splitlines())}
    identity = Extractors.identity()
    serializer = PofSerializer()
    a, b = factories(serializer)
    controls = {
        "record": A.record(),
        "min": A.min(identity),
        "max": A.max(identity),
        "sum": A.sum(identity),
        "average": A.average(identity),
        "distinct": A.distinct(identity),
        "top": A.top(2),
        "largeTop": A.top(23),
        "rank": A.top(1).order_by("balance").ascending,
        "group": A.group_by(identity, A.count()),
        "having": A.group_by(identity, A.count(), Filters.greater(identity, Int32(1))),
        "priority": A.priority(A.count()),
        "schedule": A.priority(A.count(), Timeout.NONE, 2000, Schedule.FIRST),
        "compact": A.priority(A.count(), 1, 22, Schedule.FIRST),
        "reduce": A.reduce(identity),
        "composite": A.count().and_then(A.sum(identity)),
    }
    for name, control in controls.items():
        assert a.aggregate_request(control).aggregator == frames[name], name
        assert unpack(b.aggregate_request(control), ExecuteRequest()).agent == frames[name], name
    results = {
        "topResult": [Int64(1), Int64(0)],
        "sumResult": Decimal("12.50"),
        "averageResult": Decimal("1.66666667"),
        "largeResult": Decimal("-123456789012345678901234567890.1234"),
        "emptyDistinct": [],
        "emptyReduce": {},
    }
    assert set(controls) | set(results) == frames.keys()
    with localcontext() as ctx:
        ctx.prec = 3
        for name, expected in results.items():
            actual = serializer.deserialize_result(frames[name])
            assert actual == expected
            if isinstance(expected, Decimal):
                assert actual.as_tuple() == expected.as_tuple()
    assert serializer.deserialize(frames["topResult"]) == ObjectArray((Int64(1), Int64(0)))
    assert serializer.deserialize(frames["sumResult"]) == BigDecimal(1250, 2)


@pytest.mark.parametrize("frame", ["155701", "154780dac40900", "154701a101", "154900", "150b0140", "151100006440"])
def test_invalid_result(frame: str) -> None:
    with pytest.raises(PofError):
        PofSerializer().deserialize_result(bytes.fromhex(frame))


def test_invalid_aggregations() -> None:
    for value in (
        A.top(0),
        A.sum(None),
        A.group_by("owner,balance", A.count()),
        A.top(True),
        A.top(-1),
        A.top(2**31),
        A.priority(A.count(), -2),
        A.priority(A.count(), 0, 2**63),
        A.count().and_then(A.record()),
        A.group_by("name", A.script("js", "sum")),
    ):
        with pytest.raises(UnsupportedType):
            PofSerializer().serialize_control(value)
