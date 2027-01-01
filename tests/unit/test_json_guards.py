# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Validate required operation controls without interpreting application values."""

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from coherence import Aggregators, Extractors, Filters, Processors, _json_controls
from coherence.client import NamedCacheClient, NamedCacheClientV1
from coherence.filter import AndFilter, NotFilter
from coherence.processor import CompositeProcessor, ConditionalProcessor
from coherence.serialization import JSONSerializer
from tests.unit.test_near_invalidation import options, session
from tests.unit.test_pof_controls import factories


def _invalid() -> list[Any]:
    bad: Any = None
    missing: Any = Processors.conditional_put(Filters.always(), 1)
    del missing.filter
    return [
        missing,
        Processors.conditional_put(bad, 1),
        Processors.conditional_put_all(bad, {"one": 1}),
        Processors.conditional_remove(bad),
        Processors.nop().when(bad),
        ConditionalProcessor(Filters.always(), bad),
        ConditionalProcessor(Filters.always(), Filters.never()),  # type: ignore[arg-type]
        CompositeProcessor(),
        CompositeProcessor(Processors.nop(), bad),
        Processors.conditional_put(NotFilter(bad), None),
        Processors.conditional_remove(Filters.all([Filters.always(), bad])),
        Processors.conditional_remove(Filters.any([bad])),
        Processors.conditional_put(AndFilter(Filters.never(), bad), 0),
        Processors.conditional_put(Processors.nop(), 1),  # type: ignore[arg-type]
    ]


@pytest.mark.parametrize("version", [0, 1])
def test_invalid_controls_through_request_builders(version: int) -> None:
    factory = factories(JSONSerializer())[version]
    for bad in _invalid():
        for control in (bad, Processors.nop().and_then(bad), Processors.priority(bad)):
            with pytest.raises(ValueError, match="JSON"):
                factory.invoke_request("a", control)
            for selection in (None, set(), {"a"}):
                with pytest.raises(ValueError, match="JSON"):
                    factory.invoke_all_request(control, keys=selection)
            with pytest.raises(ValueError, match="JSON"):
                factory.invoke_all_request(control, filter=Filters.always())


def test_validate_final_frame_once() -> None:
    codec = JSONSerializer()
    valid = Processors.conditional_put(Filters.always(), 42)
    encoded = codec.serialize(valid)
    rewrite = MagicMock(return_value=encoded.replace(b'{"@class": "filter.AlwaysFilter"}', b"null"))
    codec.serialize = rewrite  # type: ignore[method-assign]
    with pytest.raises(ValueError, match="JSON"):
        codec.serialize_control(valid)
    rewrite.assert_called_once_with(valid)


def test_only_control_positions_are_checked() -> None:
    codec = JSONSerializer()
    data = {"@class": "processor.ConditionalPut", "filter": None}
    custom: Any = {"@class": "example.Check", "filter": None}
    for guard in (Filters.all([]), Filters.any([]), custom):
        for operand in (0, False, "", None, data):
            action = Processors.conditional_put(guard, operand, False)
            assert codec.serialize_control(action) == codec.serialize(action)
    assert codec.serialize(data)
    custom_processor: Any = {"@class": "example.Write", "processor": None}
    wrapped = Processors.nop().and_then(custom_processor)
    assert codec.serialize_control(wrapped) == codec.serialize(wrapped)
    for factory in factories(codec):
        factory.add_index_request(Extractors.identity(), False, None)
    for item in (Aggregators.group_by("name", Aggregators.count()), Filters.event(None)):  # type: ignore[arg-type]
        assert codec.serialize_control(item) == codec.serialize(item)


def test_nested_guards_and_invalid_shapes() -> None:
    codec = JSONSerializer()
    null: Any = None
    malformed: Any = AndFilter(Filters.never(), Filters.always())
    malformed.filters.pop()
    index: Any = Extractors.conditional(Filters.always(), "id")
    index.filter = NotFilter(null)
    missing_children: Any = Filters.all([])
    missing_children.filters = None
    for control in (
        index,
        Aggregators.priority(Aggregators.group_by("name", Aggregators.count(), NotFilter(null))),
        Processors.nop().when(malformed),
        Processors.nop().when(missing_children),
    ):
        with pytest.raises(ValueError, match="JSON"):
            codec.serialize_control(control)


def test_guard_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    codec = JSONSerializer()
    guard = Filters.always()
    for _ in range(65):
        guard = Filters.negate(guard)
    with pytest.raises(ValueError, match="limit"):
        codec.serialize_control(Processors.conditional_remove(guard))
    monkeypatch.setattr(_json_controls, "_MAX_CONTROLS", 4)
    codec.serialize_control(Filters.all([Filters.always()] * 3))
    with pytest.raises(ValueError, match="limit"):
        codec.serialize_control(Filters.all([Filters.always()] * 4))


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [0, 1])
async def test_invalid_guard_does_not_dispatch_or_invalidate(version: int) -> None:
    cache: Any = (NamedCacheClientV1 if version else NamedCacheClient)("scores", session(), JSONSerializer(), options())
    cache._events_manager._send = AsyncMock()
    await cache._post_create()
    send = MagicMock(side_effect=AssertionError("invalid processor dispatched"))
    if version:
        cache._stream_handler.send_proxy_request = send
    else:
        cache._client_stub.invoke = cache._client_stub.invokeAll = send
    cache._get_remote = AsyncMock(return_value=7)
    try:
        assert await cache.get("a") == 7
        for control in _invalid():
            with pytest.raises(ValueError, match="JSON"):
                await cache.invoke("a", control)
            with pytest.raises(ValueError, match="JSON"):
                await cache.invoke_all(control, keys={"a"})
        assert await cache.get("a") == 7
        cache._get_remote.assert_awaited_once()
        send.assert_not_called()
    finally:
        await cache.release()
