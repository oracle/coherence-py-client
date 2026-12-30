# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Compare aggregate requests and results with Java NumericFixtures."""

from pathlib import Path
from typing import Any

import pytest

from coherence import Aggregators as A
from coherence import Extractors
from coherence.aggregator import EntryAggregator
from coherence.cache_service_messages_v1_pb2 import ExecuteRequest
from coherence.pof import Float64, Int64, UnsupportedType
from coherence.serialization import JSONSerializer, PofSerializer
from tests.unit.test_pof_controls import factories, unpack

IDENTITY = Extractors.identity()
PRIMITIVES: dict[str, EntryAggregator[Any]] = {
    "longSum": A.long_sum(IDENTITY),
    "longMin": A.long_min(IDENTITY),
    "longMax": A.long_max(IDENTITY),
    "doubleSum": A.double_sum(IDENTITY),
    "doubleAverage": A.double_average(IDENTITY),
    "doubleMin": A.double_min(IDENTITY),
    "doubleMax": A.double_max(IDENTITY),
}


def test_java_numeric_frames() -> None:
    path = Path(__file__).parents[1] / "fixtures/pof/NumericFixtures.hex"
    frames = {name: bytes.fromhex(data) for name, data in (line.split() for line in path.read_text().splitlines())}
    codec = PofSerializer()
    v0, v1 = factories(codec)
    for name, agent in PRIMITIVES.items():
        assert v0.aggregate_request(agent).aggregator == frames[name]
        assert unpack(v1.aggregate_request(agent), ExecuteRequest()).agent == frames[name]
    assert codec.deserialize_result(frames["sumResult"]) == Int64(2**61 + 1)
    assert codec.deserialize_result(frames["overflowResult"]) == Int64(-(2**63))
    assert codec.deserialize_result(frames["averageResult"]) == Float64(-0.75)


@pytest.mark.parametrize("agent", PRIMITIVES.values(), ids=PRIMITIVES.keys())
def test_primitive_controls_require_pof(agent: EntryAggregator[Any]) -> None:
    for control in (agent, A.group_by(IDENTITY, agent), A.priority(agent), A.count().and_then(agent)):
        for factory in factories(JSONSerializer()):
            with pytest.raises(TypeError, match="requires a POF session"):
                factory.aggregate_request(control)
        PofSerializer().serialize_control(control)
    with pytest.raises(UnsupportedType):
        PofSerializer().serialize(agent)


def test_numeric_extractor() -> None:
    encode = PofSerializer().serialize_control
    assert encode(A.long_sum("account.balance")) == encode(A.long_sum(Extractors.extract("account.balance")))
    with pytest.raises(TypeError, match="extractor"):
        A.double_min(None)  # type: ignore[arg-type]
