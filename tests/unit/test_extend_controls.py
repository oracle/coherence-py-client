# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Shared Java vectors in the actual v0 and v1 request messages."""

import json
from pathlib import Path
from typing import Any

import pytest

from coherence import Aggregators, EventOrigin, Extractors, Filters, Processors, pof
from coherence.aggregator import Schedule, Timeout
from coherence.cache_service_messages_v1_pb2 import ExecuteRequest, IndexRequest, MapListenerRequest, QueryRequest
from coherence.serialization import JSONSerializer, PofSerializer, Serializer
from tests.unit.test_pof_controls import factories, unpack


def test_java_requests() -> None:
    path = Path(__file__).parents[1] / "fixtures/pof/ExtendFixtures.hex"
    expected = {k: bytes.fromhex(v) for k, v in (line.split() for line in path.read_text().splitlines())}
    v0, v1 = factories(PofSerializer())
    identity = Extractors.identity()
    gt = Filters.greater(identity, pof.Int32(10))
    for name, event in (
        ("change", Filters.value_change(identity)),
        ("length", Filters.value_change("length()")),
        ("natural", Filters.cache_event(7, None, EventOrigin.NATURAL)),
        ("synthetic", Filters.cache_event(4, gt, EventOrigin.SYNTHETIC)),
        ("semi", Filters.semi_lite()),
    ):
        frame = expected.pop(name)
        for add in (True, False):
            assert v0.map_listener_request(add, filter=event).filter == frame
            dispatcher, _, _ = v1.map_listener_request(add, filter=event)
            assert unpack(dispatcher, MapListenerRequest()).keyOrFilter.filter == frame
    for forward in (False, True):
        index = Extractors.conditional(gt, identity, forward)
        frame = expected.pop(f"conditional-{str(forward).lower()}")
        assert v0.add_index_request(index, True).extractor == v0.remove_index_request(index).extractor == frame
        assert unpack(v1.add_index_request(index, True), IndexRequest()).extractor == frame
        assert unpack(v1.remove_index_request(index), IndexRequest()).extractor == frame
    for prefix, args in (("", ()), ("scheduled-", (Timeout.NONE, 2000, Schedule.FIRST))):
        query = Filters.priority(gt, *args)
        agent = Processors.priority(Processors.extract(identity), *args)
        assert (
            v0.keys_request(query).filter
            == unpack(v1.keys_request(query), QueryRequest()).filter
            == expected.pop(prefix + "filter")
        )
        assert (
            v0.invoke_request("a", agent).processor
            == unpack(v1.invoke_request("a", agent), ExecuteRequest()).agent
            == expected.pop(prefix + "processor")
        )
    assert not expected


def test_json_shapes() -> None:
    def fields(value: object) -> dict[str, Any]:
        return json.loads(JSONSerializer().serialize_control(value)[1:])

    pred = Filters.greater("age", 10)
    assert set(fields(Filters.value_change("length()"))) == {"@class", "extractor"}
    assert fields(Filters.cache_event())["syntheticMask"] == 3
    assert fields(Extractors.conditional(pred, "age", True)) == {
        "@class": "util.extractor.ConditionalExtractor",
        "filter": fields(pred),
        "extractor": fields(Extractors.extract("age")),
        "forwardIndex": True,
        "optimizeMV": True,
    }
    for name, delegate, task in (
        ("filter", pred, Filters.priority),
        ("processor", Processors.nop(), Processors.priority),
    ):
        payload = fields(task(delegate, 22, -1, Schedule.IMMEDIATE))
        assert payload[name] == fields(delegate)
        assert payload["schedulingPriority"] == 2
        assert payload["executionTimeout"] == 22
        assert payload["requestTimeout"] == -1
    for factory in factories(JSONSerializer()):
        with pytest.raises(TypeError, match="POF"):
            factory.map_listener_request(True, filter=Filters.semi_lite())


@pytest.mark.parametrize("serializer", [JSONSerializer(), PofSerializer()])
@pytest.mark.parametrize("event", [Filters.value_change("length()"), Filters.cache_event(), Filters.semi_lite()])
def test_listener_only(serializer: Serializer, event: Any) -> None:
    for factory in factories(serializer):
        with pytest.raises(ValueError, match="listener"):
            factory.keys_request(event)
        with pytest.raises(ValueError, match="listener"):
            factory.entries_request(Filters.negate(event))
        with pytest.raises(ValueError, match="listener"):
            factory.aggregate_request(Aggregators.count(), filter=event)


@pytest.mark.parametrize("invalid", [-2, 2**63, True, 1.2, None])
def test_timeout_limits(invalid: Any) -> None:
    for delegate, task in ((Filters.always(), Filters.priority), (Processors.nop(), Processors.priority)):
        with pytest.raises(ValueError, match="timeouts"):
            task(delegate, execution_timeout=invalid)
        with pytest.raises(ValueError, match="timeouts"):
            task(delegate, request_timeout=invalid)


def test_control_validation() -> None:
    for mask in (0, -1, 64, True):
        with pytest.raises(ValueError, match="mask"):
            Filters.cache_event(mask)
        with pytest.raises(ValueError, match="mask"):
            Filters.semi_lite(mask)
    with pytest.raises(TypeError, match="EventOrigin"):
        Filters.cache_event(origin=4)
    with pytest.raises(TypeError, match="Schedule"):
        Filters.priority(Filters.always(), scheduling_priority=3)
    with pytest.raises(TypeError, match="EntryProcessor"):
        Processors.priority(None)
    with pytest.raises(TypeError, match="forward_index"):
        Extractors.conditional(Filters.always(), "value", 1)
    for extractor in (Extractors.key(), Extractors.pof(0), Extractors.extract("a,b")):
        with pytest.raises(ValueError, match="extractor"):
            Filters.value_change(extractor)
        with pytest.raises(ValueError, match="extractor"):
            Extractors.conditional(Filters.always(), extractor)
