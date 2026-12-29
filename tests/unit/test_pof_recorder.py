# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Wire and response contracts shared by v0 and v1 query recording."""

from dataclasses import FrozenInstanceError, replace
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from google.protobuf.wrappers_pb2 import BytesValue

from coherence import Aggregators, Filters
from coherence import _pof as wire
from coherence._pof import Int32, Int32Array, Int64Array, PofError, UnsupportedType, UserType
from coherence.aggregator import IndexLookupRecord, QueryRecord, RecordType
from coherence.cache_service_messages_v1_pb2 import ExecuteRequest, NamedCacheResponse
from coherence.client import NamedCacheClient
from coherence.filter import Filter
from coherence.serialization import PofSerializer
from tests.index_controls import compare_plans
from tests.unit.test_pof_controls import factories, unpack

_PATH = Path(__file__).parents[1] / "fixtures/pof/RecorderFixtures.hex"
FRAMES = {name: bytes.fromhex(data) for name, data in (line.split() for line in _PATH.read_text().splitlines())}


def response(value: bytes) -> NamedCacheResponse:
    result = NamedCacheResponse()
    result.message.Pack(BytesValue(value=value))
    return result


@pytest.mark.parametrize("mode,frame", [(RecordType.EXPLAIN, "explainAll"), (RecordType.TRACE, "traceMixed")])
@pytest.mark.asyncio
async def test_record_requests_and_results(mode: RecordType, frame: str) -> None:
    serializer = PofSerializer()
    v0, v1 = factories(serializer)
    agent = Aggregators.record(mode)
    predicate = Filters.always()
    request = v0.aggregate_request(agent, filter=predicate)
    dispatcher = v1.aggregate_request(agent, filter=predicate)
    execute = unpack(dispatcher, ExecuteRequest())
    assert request.aggregator == execute.agent == FRAMES[mode.name.lower()]
    assert request.filter == execute.keys.filter == serializer.serialize_control(predicate)
    expected = serializer.deserialize_result(FRAMES[frame])
    assert isinstance(expected, QueryRecord) and expected.type is mode

    async def aggregate(actual: object) -> BytesValue:
        assert actual == request
        # The request was serialized before the application changed the builder.
        agent.type.clear()
        return BytesValue(value=FRAMES[frame])

    client = MagicMock(active=True)
    client._serializer = serializer
    client._session._wait_for_ready = AsyncMock()
    client._request_factory = v0
    client._client_stub.aggregate = aggregate
    assert await NamedCacheClient.aggregate(client, agent, filter=predicate) == expected
    dispatcher._next(response(FRAMES[frame]))
    dispatcher._done()
    assert dispatcher.result() == expected
    assert wire.encode(wire.decode(FRAMES[frame])) == FRAMES[frame]


def test_java_plans() -> None:
    serializer = PofSerializer()
    assert serializer.deserialize_result(FRAMES["empty"]) == QueryRecord(RecordType.TRACE, ())
    assert not serializer.deserialize_result(FRAMES["none"]).results[0].partitions
    (full,) = serializer.deserialize_result(FRAMES["explainAll"]).results
    assert full.partition_count == 257 and full.partitions == frozenset(range(257))
    (step,) = full.steps
    assert (step.filter, step.efficiency, step.key_set_size_pre, step.key_set_size_post, step.duration_millis) == (
        "GreaterFilter",
        101,
        10,
        4,
        -1,
    )
    assert step.index_lookup_records == (IndexLookupRecord("balance", "Simple: Footprint=128B, Size=3", True),)
    with pytest.raises(FrozenInstanceError):
        setattr(step, "efficiency", 0)
    first, second = serializer.deserialize_result(FRAMES["traceMixed"]).results
    assert first.partitions == {0, 63, 128, 256}
    assert second.partitions == full.partitions - first.partitions
    lookup, scan = first.steps
    assert lookup.index_lookup_records == (IndexLookupRecord("balance", None, False),)
    assert lookup.key_set_size_pre == lookup.key_set_size_post == scan.key_set_size_pre == 3
    assert scan.key_set_size_post == 1 and not scan.index_lookup_records
    assert second.steps[0].key_set_size_post == 2 and second.steps[0].duration_millis == 2**34
    nested = serializer.deserialize_result(FRAMES["nested"]).results[0].steps[0]
    assert nested.filter == "AndFilter" and nested.key_set_size_post == 0
    assert [(s.filter, s.key_set_size_post) for s in nested.sub_steps] == [("GreaterFilter", 4), ("EqualsFilter", 0)]


def partial(mask: UserType, *steps: object) -> UserType:
    return UserType(261, 0, ((0, mask), (1, list(steps))))


def mask(count: int = 257, mode: int = 3, *fields: tuple[int, object]) -> UserType:
    return UserType(171, 0, ((0, Int32(count)), (1, Int32(mode)), *fields))


def plan(*parts: object) -> bytes:
    return wire.encode(UserType(260, 0, ((0, Int32(0)), (1, list(parts)))))


@pytest.mark.parametrize(
    "bad",
    [
        mask(0),
        mask(wire._MAX_VALUES + 1),
        mask(10, 4),
        mask(10, 0, (2, Int32Array((1,)))),
        mask(10, 1),
        mask(10, 1, (2, Int32Array((0, 0)))),
        mask(10, 1, (2, Int32Array((-1,)))),
        mask(10, 1, (2, Int32Array((3, 7)))),
        mask(65, 2, (3, Int64Array((0,)))),
        mask(65, 2, (3, Int64Array((0, 2)))),
        mask(65, 2, (3, Int32Array((0, 1)))),
        mask(10, 1, (2, Int32Array((0,))), (3, Int64Array((1,)))),
    ],
)
def test_bad_partition_set(bad: UserType) -> None:
    with pytest.raises(PofError):
        PofSerializer().deserialize_result(plan(partial(bad)))


@pytest.mark.parametrize(
    "data",
    [
        plan(partial(mask()), partial(mask())),
        plan(partial(mask(10, 0)), partial(mask(20))),
        plan(UserType(261, 1, ())),
        plan(partial(mask(), UserType(262, 0, ((0, "step"), (5, []), (6, []), (7, "new"))))),
        plan(partial(mask(), UserType(262, 0, ((0, "step"), (5, []), (6, [None]))))),
        plan(
            partial(
                mask(), UserType(262, 0, ((0, "step"), (5, [UserType(263, 0, ((0, "id"), (2, Int32(1))))]), (6, [])))
            )
        ),
        wire.encode(UserType(260, 0, ((1, []),))),
        wire.encode(UserType(260, 0, ((0, Int32(2)), (1, [])))),
        wire.encode(UserType(260, 0, ((0, Int32(0)), (1, wire.ObjectArray(()))))),
        FRAMES["traceMixed"][:-1],
        FRAMES["empty"] + b"\x40",
    ],
)
def test_invalid_java_plan(data: bytes) -> None:
    with pytest.raises(PofError):
        PofSerializer().deserialize_result(data)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "data", [b"", b"\x15\x64", FRAMES["empty"], wire.encode(UserType(10001, 0, ())), plan(UserType(10001, 0, ()))]
)
async def test_require_expected_response_without_application_readers(data: bytes) -> None:
    serializer = PofSerializer()
    v0, v1 = factories(serializer)
    client = MagicMock(active=True)
    client._serializer = serializer
    client._session._wait_for_ready = AsyncMock()
    client._request_factory = v0
    client._client_stub.aggregate = AsyncMock(return_value=BytesValue(value=data))
    agent = Aggregators.record()
    with patch("coherence._pof_controls.ResultReader.read_record", side_effect=AssertionError):
        with pytest.raises(PofError):
            await NamedCacheClient.aggregate(client, agent)
        with pytest.raises(PofError):
            v1.aggregate_request(agent)._next(response(data))


def test_only_standalone_recorder_and_supported_filters() -> None:
    class LimitFilter(Filter):
        pass

    class PartitionedFilter(Filter):
        pass

    invalid = Aggregators.record()
    invalid.type["enum"] = "other"
    for factory in factories(PofSerializer()):
        for agent in [
            invalid,
            Aggregators.priority(Aggregators.record()),
            Aggregators.group_by("name", Aggregators.record()),
        ]:
            with pytest.raises(UnsupportedType):
                factory.aggregate_request(agent)
        for keys in (set(), {"a"}):
            with pytest.raises(UnsupportedType):
                factory.aggregate_request(Aggregators.record(), keys=keys)
        for predicate in (LimitFilter(), PartitionedFilter()):
            with pytest.raises(UnsupportedType):
                factory.aggregate_request(Aggregators.record(), filter=predicate)
        for selector in (Filters.always().associated_with("a"), Filters.for_keys(Filters.always(), {"a"})):
            with pytest.raises(ValueError, match="query-only"):
                factory.aggregate_request(Aggregators.record(), filter=selector)
    with pytest.raises(UnsupportedType):
        PofSerializer().serialize_control(Aggregators.record(), query=True)


def test_compare_observers_checks_masks_and_lookup_details() -> None:
    report = PofSerializer().deserialize_result(FRAMES["explainAll"])
    (full,) = report.results
    row: dict[str, Any] = {
        "partitionSet": {"bits": [-1, -1, -1, -1, 1], "partitionCount": 257},
        "steps": [
            {
                "filter": "GreaterFilter",
                "efficiency": 101,
                "keySetSizePre": 10,
                "keySetSizePost": 4,
                "duration": 999,
                "indexLookupRecords": [{"extractor": "balance", "ordered": True, "index": "Simple: Size=4"}],
                "subSteps": [],
            }
        ],
    }
    observer = {"type": {"enum": "EXPLAIN"}, "results": [row]}
    assert compare_plans(report, observer)["results"]
    for parts in [(), (full, full), (replace(full, partitions=frozenset(range(256))),)]:
        with pytest.raises(AssertionError):
            compare_plans(replace(report, results=parts), observer)
    row["steps"][0]["indexLookupRecords"][0]["ordered"] = False
    with pytest.raises(AssertionError):
        compare_plans(report, observer)
