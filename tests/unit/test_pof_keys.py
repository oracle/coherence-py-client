# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from google.protobuf.wrappers_pb2 import BytesValue

from coherence import Filters, Processors
from coherence import _pof as wire
from coherence.cache_service_messages_v1_pb2 import MapEventMessage, NamedCacheResponse
from coherence.client import NamedCacheClient, NamedCacheClientV1, _entry_deserializer, _key_deserializer
from coherence.common_messages_v1_pb2 import BinaryKeyAndValue, OptionalValue
from coherence.event import MapEvent, MapListener, _MapEventsManagerV1
from coherence.pof import PofContext
from coherence.serialization import JSONSerializer, PofSerializer, _FrameSerializer
from coherence.util import KeyTransformer, KeyValueTransformer, RequestFactory, RequestFactoryV1
from tests.pof_types import Key, boxed_key_context, new_context, register_key
from tests.unit.pof_manifest import load_manifest
from tests.unit.test_near_invalidation import options, session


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
    client._get_all_remote = api._get_all_remote.__get__(client)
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
    listener: MapListener[Any, Any] = MapListener()
    with patch.object(manager, "_send", new_callable=AsyncMock):
        await manager._register_key_listener(listener, first)
        await manager._register_key_listener(listener, second)
        assert len(manager._key_map) == 2
        for obj in (first, second):
            message = MapEventMessage(id=1, key=native.serialize_key(obj), newValue=native.serialize("value"))
            event: MapEvent[Any, Any] = MapEvent(MagicMock(), message, native)
            assert manager._group_for_event(event) is manager._key_map[message.key]
            assert event.key.identifier == obj.identifier
        with pytest.raises(wire.PofError, match="non-reproducible"):
            await manager._remove_key_listener(listener, ApplicationKey("x", 9))
        assert len(manager._key_map) == 2
        await manager._remove_key_listener(listener, ApplicationKey("x"))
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
    client = MagicMock(active=True, _near_cache=None)
    client._get_remote = NamedCacheClient._get_remote.__get__(client)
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
        dispatcher._done()
        assert dispatcher.result() == expected


def key_fixtures() -> dict[str, bytes]:
    path = Path(__file__).parents[1] / "fixtures/pof/KeyIdentityFixtures.hex"
    return {name: bytes.fromhex(frame) for name, frame in (line.split() for line in path.read_text().splitlines())}


def test_java_primitive_and_boxed_key_identity() -> None:
    frames = key_fixtures()
    context = PofContext()
    register_key(context)
    primitive, boxed = PofSerializer(context), PofSerializer(boxed_key_context())
    for n in (0, 1, 42, 2**53 + 1):
        key = Key(n, "west")
        for prefix, codec in (("primitive", primitive), ("boxed", boxed)):
            expected = frames[f"{prefix}{n}"]
            assert codec.serialize_key(key) == expected
            assert codec.deserialize_key(expected) == key
        assert (frames[f"primitive{n}"] == frames[f"boxed{n}"]) == (n > 22)
        # Value readers can accept the alternate schema, but a key must retain its bytes.
        assert primitive.deserialize(frames[f"boxed{n}"]) == key
    with pytest.raises(wire.PofError):
        primitive.deserialize_key(frames["boxednull"])


@pytest.mark.parametrize("encoded", [False, True])
@pytest.mark.parametrize("name", ["boxed0", "boxed1"])
def test_mismatched_returned_keys(name: str, encoded: bool) -> None:
    context = PofContext()
    register_key(context)
    native = PofSerializer(context)
    codec = _FrameSerializer(native) if encoded else native
    frame = key_fixtures()[name]
    key = BytesValue(value=frame)
    entry = BinaryKeyAndValue(key=frame, value=native.serialize("value"))
    response = NamedCacheResponse()
    event: MapEvent[Any, Any] = MapEvent(MagicMock(), MapEventMessage(id=1, key=frame), codec)
    with pytest.raises(wire.PofError, match="non-reproducible"):
        _key_deserializer(codec, key)
    with pytest.raises(wire.PofError, match="non-reproducible"):
        _entry_deserializer(codec, entry)
    response.message.Pack(key)
    with pytest.raises(wire.PofError, match="non-reproducible"):
        KeyTransformer(codec).transform(response)
    response.message.Pack(entry)
    with pytest.raises(wire.PofError, match="non-reproducible"):
        KeyValueTransformer(codec).transform(response)
    with pytest.raises(wire.PofError, match="non-reproducible"):
        _ = event.key
    assert codec.deserialize_key(key_fixtures()["primitive1"]) == Key(1, "west")


def test_lossy_portable_keys_rejected_before_dispatch() -> None:
    codec = serializer()
    bad = ApplicationKey("a", 1)
    assert codec.deserialize(codec.serialize(bad)) != bad
    for factory in (RequestFactory("cache", "", codec), RequestFactoryV1("cache", 1, "", codec, lambda: 1.0)):
        with pytest.raises(wire.PofError, match="non-reproducible"):
            factory.put_request(bad, "value")
        with pytest.raises(wire.PofError, match="non-reproducible"):
            factory.get_all_request({"good", bad})
    with pytest.raises(wire.PofError, match="non-reproducible"):
        codec.serialize_control(Filters.for_keys(Filters.always(), [bad]), query=True)
    with pytest.raises(wire.PofError, match="non-reproducible"):
        codec.serialize_control(Filters.always().associated_with(bad), query=True)
    with pytest.raises(wire.PofError, match="non-reproducible"):
        codec.serialize_control(Processors.conditional_put_all(Filters.always(), {bad: "value"}))


def test_equal_keys_with_unstable_bytes_are_rejected() -> None:
    # A lossy reader changes a field deliberately ignored by ApplicationKey.__eq__.
    codec = PofSerializer(
        PofContext().register(
            10201,
            ApplicationKey,
            read=lambda r: ApplicationKey((r.read_string(0) or "").lower()),
            write=lambda w, k: w.write_string(0, k.identifier),
        )
    )
    with pytest.raises(wire.PofError, match="non-reproducible"):
        codec.serialize_key(ApplicationKey("A"))
    assert codec.deserialize_key(codec.serialize_key(ApplicationKey("a"))).identifier == "a"


def test_noncanonical_float_key() -> None:
    codec = PofSerializer()
    alternate_nan = bytes.fromhex("15457ff8000000000001")
    assert codec.deserialize(alternate_nan) == wire.Float64(float("nan"))
    with pytest.raises(wire.PofError, match="non-reproducible"):
        codec.deserialize_key(alternate_nan)


def test_embedded_similarity_result_key_must_reproduce_its_bytes() -> None:
    context = PofContext()
    register_key(context)
    codec = PofSerializer(context)
    for name in ("primitive1", "boxed1"):
        # QueryResult (936) with a key at 0, implicit zero distance and null value.
        data = bytes.fromhex("15a80e0000") + key_fixtures()[name][1:] + bytes.fromhex("026440")
        if name == "primitive1":
            assert codec.deserialize_result(data).key == Key(1, "west")
        else:
            with pytest.raises(wire.PofError, match="non-reproducible"):
                codec.deserialize_result(data)


@pytest.mark.asyncio
@pytest.mark.parametrize("client", [NamedCacheClient, NamedCacheClientV1])
async def test_invalid_incoming_key_cannot_warm_or_leave_a_stale_front(client: Any) -> None:
    context = PofContext()
    register_key(context)
    codec = PofSerializer(context)
    handle = client("orders", session(), codec, options())
    manager = handle._events_manager
    manager._send = AsyncMock()
    await handle._post_create()
    bad = key_fixtures()["boxed1"]

    async def results() -> Any:
        for key in (codec.serialize_key("ok"), bad):
            yield _entry_deserializer(codec, BinaryKeyAndValue(key=key, value=codec.serialize("value")))

    try:
        handle._get_all_remote = AsyncMock(side_effect=lambda _: results())
        with pytest.raises(wire.PofError, match="non-reproducible"):
            await handle.get_all({"ok", Key(1, "west")})
        assert handle.near_cache_stats.size == handle.near_cache_stats.puts == 0
        handle._get_remote = AsyncMock(return_value="warm")
        assert await handle.get("ok") == "warm"
        assert handle.near_cache_stats.size == 1
        (fid,) = manager._filter_id_listener_group_map
        await manager._deliver(MapEventMessage(id=2, key=bad, filterIds=[fid]))
        assert handle._near_cache.disabled and handle.near_cache_stats.size == 0
        handle._get_remote.return_value = "fresh"
        assert await handle.get("ok") == "fresh"
    finally:
        await handle.release()
