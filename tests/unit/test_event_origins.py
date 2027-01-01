# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Cache event origins are validated after the final JSON encoding."""

import json
from typing import Any
from unittest.mock import MagicMock

import pytest

from coherence import Filters
from coherence.event import MapListener
from coherence.serialization import JSONSerializer
from tests.unit.test_pof_controls import factories
from tests.unit.test_subscriptions import Wire


@pytest.mark.parametrize("value", [None, 0, 4, -1, True, False, 1.5, 1.0, "1"])
@pytest.mark.parametrize("nested", [False, True])
def test_final_origin_rejects_invalid_types_and_bits(value: Any, nested: bool) -> None:
    codec = JSONSerializer()
    node: Any = {"@class": "util.filter.CacheEventFilter", "mask": 7, "filter": None, "syntheticMask": value}
    if nested:
        node = {"@class": "filter.MapEventTransformerFilter", "filter": node, "transformer": {"@class": "app.T"}}
    codec.serialize = MagicMock(return_value=b"\x15" + json.dumps(node).encode())  # type: ignore[method-assign]
    for factory in factories(codec):
        with pytest.raises(ValueError, match="origin"):
            factory.map_listener_request(True, filter=Filters.cache_event())


@pytest.mark.parametrize("origin", [1, 2, 3])
def test_valid_origins_and_application_payloads(origin: int) -> None:
    codec = JSONSerializer()
    control = Filters.cache_event()
    control.syntheticMask = origin
    assert codec.serialize_control(control) == codec.serialize(control)
    # Only CacheEventFilter's own origin slot is interpreted as an origin mask.
    assert codec.serialize_control({"@class": "app.Event", "syntheticMask": None})
    assert codec.serialize_control(Filters.event(Filters.equals("syntheticMask", 0)))


@pytest.mark.parametrize("version", [0, 1])
@pytest.mark.asyncio
async def test_invalid_origin_does_not_register_or_start_transport(version: int) -> None:
    w = Wire(version, JSONSerializer())
    try:
        control = Filters.cache_event()
        control.syntheticMask = 0
        w.manager._send = MagicMock(side_effect=AssertionError("listener dispatched"))
        with pytest.raises(ValueError, match="origin"):
            await w.manager._register_filter_listener(MapListener(), control)
        assert not w.manager._filter_map
        assert not w.manager._filter_id_listener_group_map
        w.manager._send.assert_not_called()
        w.check_idle()
    finally:
        await w.close()
