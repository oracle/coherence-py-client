# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

from dataclasses import dataclass, field
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from google.protobuf.wrappers_pb2 import BytesValue

from coherence import _pof as wire
from coherence.cache_service_messages_v1_pb2 import MapEventMessage, NamedCacheResponse
from coherence.client import NamedCacheClient, NamedCacheClientV1
from coherence.common_messages_v1_pb2 import BinaryKeyAndValue, OptionalValue
from coherence.event import MapEvent, MapListener, _MapEventsManagerV1
from coherence.pof import PofContext
from coherence.serialization import JSONSerializer, PofSerializer
from coherence.util import KeyTransformer, KeyValueTransformer, RequestFactory, RequestFactoryV1
from tests.pof_types import Key, new_context, register_key
from tests.unit.pof_manifest import load_manifest


def test_key_frames() -> None:
    context = new_context()
    register_key(context)
    native = PofSerializer(context)
    key = Key(2**53 + 1, "west")
    expected = next(v for v in load_manifest()["vectors"] if v["id"] == "composite-key")
    assert native.serialize_key(key).hex() == expected["framedHex"]
    keys = [
        True,
        wire.Int16(1),
        wire.Int32(1),
        wire.Int64(1),
        wire.Float32(1.0),
        wire.Float64(1.0),
        wire.Float64(-0.0),
        wire.Float64(0.0),
        "1",
        key,
    ]
    frames = native.serialize_keys(keys)
    assert len(set(frames)) == len(keys)
    assert [native.deserialize_key(f) for f in frames] == keys
    assert JSONSerializer().serialize_key(1) == b"\x151"


@pytest.mark.parametrize(
    "bad", [None, 1, 1.0, b"a", [], {}, wire.Int32Array((1,)), wire.Compact(wire.Int32(1)), wire.UserType(52, 0, ())]
)
def test_unsupported_keys(bad: Any) -> None:
    native = PofSerializer()
    for factory in (
        RequestFactory("cache", "scope", native),
        RequestFactoryV1("cache", 1, "scope", native, lambda: 1.0),
    ):
        with pytest.raises(wire.UnsupportedType):
            factory.put_request(bad, "value")
        with pytest.raises(wire.UnsupportedType):
            factory.contains_key_request(bad)
        with pytest.raises(wire.UnsupportedType):
            factory.remove_mapping_request(bad, "value")
        with pytest.raises(wire.UnsupportedType):
            factory.replace_mapping_request(bad, "from", "to")
    if type(bad) not in (int, float):
        with pytest.raises(wire.UnsupportedType):
            native.deserialize_key(native.serialize(bad))


@dataclass(frozen=True)
class ApplicationKey:
    # Python identity and wire identity deliberately use different fields.
    identifier: str = field(compare=False)
    local: int = 0


def serializer() -> PofSerializer:
    context = PofContext().register(
        10201,
        ApplicationKey,
        read=lambda r: ApplicationKey(r.read_string(0) or ""),
        write=lambda w, k: w.write_string(0, k.identifier),
    )
    return PofSerializer(context)


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [0, 1])
async def test_bulk_collisions_rejected_before_dispatch(version: int) -> None:
    native = serializer()
    client = MagicMock(active=True, _near_cache=None)
    client._session._wait_for_ready = AsyncMock()
    api: Any
    if version:
        client._request_factory = RequestFactoryV1("cache", 1, "", native, lambda: 1.0)
        api = NamedCacheClientV1
    else:
        client._request_factory = RequestFactory("cache", "", native)
        api = NamedCacheClient
    values = {ApplicationKey("a", 1): "one", ApplicationKey("a", 2): "two"}
    with pytest.raises(wire.PofError, match="same POF encoding"):
        await api.put_all(client, values)
    with pytest.raises(wire.PofError, match="same POF encoding"):
        await api.get_all(client, set(values))
    client._client_stub.putAll.assert_not_called()
    client._client_stub.getAll.assert_not_called()
    client._stream_handler.register_observer.assert_not_called()


@pytest.mark.asyncio
async def test_event_index_uses_framed_key_not_python_equality() -> None:
    native = serializer()
    manager: _MapEventsManagerV1[Any, Any] = _MapEventsManagerV1(
        MagicMock(), MagicMock(), native, MagicMock(), MagicMock()
    )
    first, second = ApplicationKey("x"), ApplicationKey("y")
    assert first == second
    left, right = MagicMock(add_listener=AsyncMock()), MagicMock(add_listener=AsyncMock())
    left.remove_listener = AsyncMock()
    listener: MapListener[Any, Any] = MapListener()
    with patch.object(manager, "_new_key_group", side_effect=[left, right]):
        await manager._register_key_listener(listener, first)
        await manager._register_key_listener(listener, second)
        await manager._remove_key_listener(listener, ApplicationKey("x", 9))
        left.remove_listener.assert_awaited_once_with(listener)
    for obj, group in [(first, left), (second, right)]:
        message = MapEventMessage(id=1, key=native.serialize_key(obj), newValue=native.serialize("value"))
        event: MapEvent[Any, Any] = MapEvent(MagicMock(), message, native)
        assert manager._group_for_event(event) is group
        assert event.key.identifier == obj.identifier
    manager._key_group_unsubscribed(first)
    assert set(manager._key_map) == {native.serialize_key(second)}


def test_typed_page_and_bulk_results_reject_invalid_keys() -> None:
    native = PofSerializer()
    bad = native.serialize([wire.Int64(1)])
    response = NamedCacheResponse()
    response.message.Pack(BytesValue(value=bad))
    with pytest.raises(wire.UnsupportedType):
        KeyTransformer(native).transform(response)
    response.message.Pack(BinaryKeyAndValue(key=bad, value=bad))
    with pytest.raises(wire.UnsupportedType):
        KeyValueTransformer(native).transform(response)


@pytest.mark.asyncio
async def test_get_or_default_distinguishes_absent_from_null() -> None:
    native = PofSerializer()
    default = "absent"
    client = MagicMock(active=True)
    client._session._wait_for_ready = AsyncMock()
    client._request_factory = RequestFactory("cache", "", native)
    factory = RequestFactoryV1("cache", 1, "", native, lambda: 1.0)
    for present, value, expected in [
        (False, b"", default),
        (True, native.serialize(None), None),
        (True, native.serialize(False), False),
    ]:
        result = OptionalValue(present=present, value=value)
        client._client_stub.get = AsyncMock(return_value=result)
        assert await NamedCacheClient.get_or_default(client, "key", default) == expected
        response = NamedCacheResponse()
        response.message.Pack(result)
        dispatcher = factory.get_request("key", default)
        dispatcher._next(response)
        assert dispatcher.result() == expected
