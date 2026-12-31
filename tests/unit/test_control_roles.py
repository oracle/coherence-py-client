# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.
"""Final entry roles and embedded targets are checked before execution."""

import json
from typing import Any
from unittest.mock import MagicMock

import pytest

from coherence import Aggregators, Extractors, Filters, Processors
from coherence.comparator import ExtractorComparator, SafeComparator
from coherence.filter import MapEventFilter
from coherence.serialization import JSONSerializer, PofSerializer
from tests.unit.test_pof_controls import factories


@pytest.mark.parametrize("codec", [JSONSerializer(), PofSerializer()])
def test_entry_roles_and_comparison_children(codec: Any) -> None:
    event = MapEventFilter.from_filter(Filters.always())
    invalid: list[Any] = [event, Filters.negate(event), Filters.all([event])]
    comparison = Filters.equals("score", 7)
    comparison.extractor = None
    invalid.append(comparison)
    for factory in factories(codec):
        for predicate in invalid:
            for call in (
                lambda: factory.entries_request(predicate),
                lambda: factory.invoke_all_request(Processors.nop(), filter=predicate),
                lambda: factory.invoke_request("a", Processors.conditional_put(predicate, 0)),
            ):
                with pytest.raises((ValueError, TypeError)):
                    call()
    assert codec.serialize_control(event)


def test_final_replacements_nested_roles_and_targets() -> None:
    codec = JSONSerializer()
    event = {"@class": "util.filter.MapEventFilter", "mask": 7, "filter": None}
    extractor = {
        "@class": "extractor.ConditionalExtractor",
        "filter": event,
        "extractor": {"@class": "extractor.IdentityExtractor"},
    }
    bad: list[Any] = [
        {"@class": "filter.NotFilter", "filter": event},
        {"@class": "comparator.ExtractorComparator", "extractor": None},
        {"@class": "filter.EqualsFilter", "extractor": None, "value": None},
        {"@class": "filter.EqualsFilter", "extractor": extractor, "value": None},
        {
            "@class": "comparator.SafeComparator",
            "comparator": {"@class": "comparator.ExtractorComparator", "extractor": extractor},
        },
        {"@class": "processor.ConditionalPut", "filter": event, "value": None},
    ]
    for keys in (["a", "a"], [True, True]):
        bad.append(
            {
                "@class": "processor.ConditionalPutAll",
                "filter": {"@class": "filter.AlwaysFilter"},
                "entries": {"entries": [{"key": k, "value": None} for k in keys]},
            }
        )
    original = codec.serialize
    for node in bad:
        codec.serialize = MagicMock(return_value=b"\x15" + json.dumps(node).encode())
        with pytest.raises(ValueError):
            codec.serialize_control(Processors.nop())
        codec.serialize.assert_called_once()
    codec.serialize = original


def test_optional_data_and_valid_nested_controls() -> None:
    codec = JSONSerializer()
    data = {"@class": "filter.MapEventFilter", "mask": None}
    for value in (None, 0, False, "", data):
        agent = Processors.conditional_put(Filters.always(), value)
        assert codec.serialize_control(agent) == codec.serialize(agent)
    for control in (
        SafeComparator(),
        Filters.event(None),
        Aggregators.group_by("score", Aggregators.count()),
        Processors.conditional_put_all(Filters.always(), {}),
        ExtractorComparator(Extractors.conditional(Filters.always(), "score")),
    ):
        assert codec.serialize_control(control) == codec.serialize(control)


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [0, 1])
async def test_rejection_precedes_readiness_and_near_fence(version: int) -> None:
    from unittest.mock import AsyncMock

    from coherence.client import NamedCacheClient, NamedCacheClientV1
    from tests.unit.test_near_invalidation import options, session

    cache: Any = (NamedCacheClientV1 if version else NamedCacheClient)("scores", session(), JSONSerializer(), options())
    cache._events_manager._send = AsyncMock()
    await cache._post_create()
    cache._get_remote = AsyncMock(return_value=7)
    fail = MagicMock(side_effect=AssertionError("invalid control dispatched"))
    if version:
        cache._stream_handler.send_proxy_request = fail
    else:
        cache._client_stub.invoke = cache._client_stub.invokeAll = fail
    try:
        assert await cache.get("a") == 7
        event = Filters.event(Filters.always())
        action = Processors.conditional_put(Filters.always(), 42).and_then(Processors.conditional_put(event, 0))
        with pytest.raises(ValueError):
            await cache.invoke("a", action)
        with pytest.raises(ValueError):
            await cache.invoke_all(action, keys={"a"})
        assert await cache.get("a") == 7
        cache._get_remote.assert_awaited_once()
        fail.assert_not_called()
    finally:
        await cache.release()


def test_embedded_identity_preserves_scalar_types_and_order() -> None:
    codec = JSONSerializer()

    def check(keys: list[Any]) -> None:
        node = {
            "@class": "processor.ConditionalPutAll",
            "filter": {"@class": "filter.AlwaysFilter"},
            "entries": {"entries": [{"key": k, "value": None} for k in keys]},
        }
        codec.serialize_control(node)

    check([True, 1, "1", {"@class": "math.BigInt", "value": "1"}])
    check([{"id": 1, "tenant": "east"}, {"tenant": "east", "id": 1}])
    payload = (
        b'\x15{"@class":"processor.ConditionalPutAll","filter":{"@class":"filter.AlwaysFilter"},'
        b'"entries":{"entries":[{"key":"a","value":1},{"key":"\\u0061","value":2}]}}'
    )
    codec.serialize = MagicMock(return_value=payload)
    with pytest.raises(ValueError, match="Duplicate"):
        codec.serialize_control(Processors.nop())
