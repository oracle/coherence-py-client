# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Conformance, ownership and transport boundaries for preframed POF values."""

from dataclasses import FrozenInstanceError
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from google.protobuf.wrappers_pb2 import BytesValue
from pymitter import EventEmitter

from coherence import CacheOptions, PofFrame
from coherence import _pof as wire
from coherence.cache_service_messages_v1_pb2 import NamedCacheRequest, NamedCacheResponse, PutAllRequest, PutRequest
from coherence.client import NamedCacheClient, NamedCacheClientV1, OperationNotSupportedError
from coherence.common_messages_v1_pb2 import OptionalValue
from coherence.event import MapListener
from coherence.filter import MapEventFilter
from coherence.pof import PofContext, PofError
from coherence.serialization import JSONSerializer, PofSerializer, _FrameSerializer
from coherence.util import RequestFactory, RequestFactoryV1
from tests.pof_controls import controls
from tests.pof_frames import account_frames
from tests.pof_types import Key, NewAccount, register_key
from tests.unit.pof_manifest import load_manifest

S1 = load_manifest()
FIRST, SECOND = account_frames()
NULL = PofFrame(b"\x15\x64")


@pytest.mark.parametrize("vector", S1["vectors"] + S1["portable"]["vectors"], ids=lambda v: v["id"])
def test_java_frames(vector: dict[str, Any]) -> None:
    data = bytes.fromhex(vector["framedHex"])
    assert bytes(PofFrame(data)) == data


@pytest.mark.parametrize("vector", S1["invalid"], ids=lambda v: v["id"])
def test_java_invalid_frames(vector: dict[str, Any]) -> None:
    with pytest.raises(PofError):
        PofFrame(bytes.fromhex(vector["framedHex"]))


def supplemental_frames() -> dict[str, bytes]:
    serializer = PofSerializer()
    frames = {
        f"Control/{k}": serializer.serialize_control(v, query=not isinstance(v, MapEventFilter))
        for k, v in controls().items()
    }
    for path in sorted((Path(__file__).parents[1] / "fixtures/pof").glob("*Fixtures.hex")):
        if path.stem == "MapDeltaFixtures":
            # Four unlabeled maps followed by three binary deltas.
            for index, data in enumerate(path.read_text().splitlines()[:4]):
                frames[f"{path.stem}/{index}"] = bytes.fromhex(data)
            continue
        for line in path.read_text().splitlines():
            if path.stem == "ProjectionFixtures":
                name, fmt, data = line.split()
                if fmt != "pof":
                    continue
            else:
                name, data = line.split()
            frames[f"{path.stem}/{name}"] = bytes.fromhex(data)
    return frames


SUPPLEMENTAL = supplemental_frames()


@pytest.mark.parametrize("case", SUPPLEMENTAL)
def test_forward_supplemental_frames(case: str) -> None:
    data = SUPPLEMENTAL[case]
    assert bytes(PofFrame(data)) == data


def packed(number: int) -> bytes:
    writer = wire._Writer()
    writer.packed(number, 128)
    return bytes(writer.data)


@pytest.mark.parametrize("tag,precision,maximum", [(0x47, 7, 96), (0x48, 16, 384), (0x49, 34, 6144)])
def test_frame_decimal_bounds(tag: int, precision: int, maximum: int) -> None:
    def frame(n: int, scale: int) -> bytes:
        return bytes([0x15, tag]) + packed(n) + packed(scale)

    limit = 10**precision
    for n in (1 - limit, 0, limit - 1):
        for scale in (1 - maximum, maximum):
            data = frame(n, scale)
            assert bytes(PofFrame(data)) == data
    for n, scale in [(-limit, 0), (limit, 0), (1, -maximum), (1, maximum + 1)]:
        with pytest.raises(PofError, match="decimal"):
            PofFrame(frame(n, scale))


@pytest.mark.parametrize("code", [0, 127, 128, 0x7FF, 0x800, 0x20AC, 0xFFFF])
def test_frame_character(code: int) -> None:
    # A character has no length prefix. Its next byte starts the next tagged value.
    data = b"\x15\x57\x02\x4d" + chr(code).encode() + b"\x64"
    assert bytes(PofFrame(data)) == data


@pytest.mark.parametrize(
    "root",
    [
        "4d",
        "4d80",
        "4dc080",
        "4dc2",
        "4dc241",
        "4de08080",
        "4deda080",
        "4de282",
        "4df09f8c8d",
        "4700",
        "48800000",
        "49008000",
        "49" + "ff" * 19 + "0100",
        "57",
        "5740",
        "57016464",
        "570264",
        "57014dff",
        "570150",
        "57014700",
    ],
)
def test_invalid_structural_frames(root: str) -> None:
    with pytest.raises(PofError):
        PofFrame(bytes.fromhex("15" + root))


def test_frame_array_limits_and_typed_read(monkeypatch: pytest.MonkeyPatch) -> None:
    for root in ("5700", "4d61", "47a21302"):
        data = bytes.fromhex("15" + root)
        assert bytes(PofFrame(data)) == data
        codec = PofSerializer()
        assert codec.serialize(codec.deserialize(data)) == data

    # Unknown user type 10003 with an Object[] of a collection, char and decimal.
    data = bytes.fromhex("15939c010000570355014d614dc2a347a2130240")
    assert bytes(PofFrame(data)) == data
    with pytest.raises(wire.LimitError):
        PofFrame(b"\x15" + b"\x57\x01" * 65 + b"\x64")
    monkeypatch.setattr(wire, "_MAX_VALUES", 5)
    with pytest.raises(wire.LimitError):
        PofFrame(data)


def test_owned_bytes_and_boundaries(monkeypatch: pytest.MonkeyPatch) -> None:
    source = bytearray(FIRST.data)
    frame = PofFrame(memoryview(source))
    source[:] = bytes(len(source))
    assert frame == FIRST and bytes(frame) == FIRST.data
    with pytest.raises(FrozenInstanceError):
        setattr(frame, "data", source)
    assert PofFrame(wire.encode(b"")) != NULL
    assert PofFrame(wire.encode("")) != NULL
    for data in [b"", b"\x15", FIRST.data[1:], FIRST.data + b"\x40", b"\x15\x55\x01\x4e\x03x", b"\x15\x55\x01\x4a\x02"]:
        with pytest.raises(PofError):
            PofFrame(data)
    with pytest.raises(TypeError):
        PofFrame(10)  # type: ignore[arg-type]
    with pytest.raises(wire.LimitError):
        PofFrame(b"\x15" + b"\x55\x01" * 65 + b"\x64")
    monkeypatch.setattr(wire, "_MAX_BYTES", len(FIRST.data) - 1)
    assert PofFrame(FIRST.data) == FIRST
    with pytest.raises(wire.LimitError):
        PofFrame(bytearray(FIRST.data + b"x"))


def test_frames_are_never_implicit_values_or_keys() -> None:
    typed = PofSerializer()
    encoded = _FrameSerializer(typed)
    assert typed.deserialize(typed.serialize(FIRST.data)) == FIRST.data
    assert typed.serialize(FIRST.data) != FIRST.data
    assert encoded.serialize(FIRST) == FIRST.data
    for value in [FIRST, [FIRST]]:
        with pytest.raises(TypeError, match="PofFrame"):
            JSONSerializer().serialize(value)
        with pytest.raises(wire.UnsupportedType):
            typed.serialize(value)
    with pytest.raises(PofError):
        encoded.serialize_key(FIRST)
    with pytest.raises(PofError):
        PofContext().register(10002, PofFrame, read=MagicMock(), write=MagicMock())
    for value in (FIRST.data, None, "Ada"):
        with pytest.raises(TypeError):
            encoded.serialize(value)


def test_no_application_value_codec_even_when_registered() -> None:
    never = MagicMock(side_effect=AssertionError("application codec invoked"))
    context = PofContext().register(10002, NewAccount, version=2, read=never, write=never)
    register_key(context)
    codec = _FrameSerializer(PofSerializer(context))
    key = Key(2**53 + 1, "west")
    assert codec.deserialize_key(codec.serialize_key(key)) == key
    assert codec.serialize(FIRST) == FIRST.data
    assert codec.deserialize(SECOND.data) == SECOND
    never.assert_not_called()


@pytest.mark.parametrize(
    "serializer,value",
    [(JSONSerializer(), 42), (PofSerializer(), wire.Int32(42)), (_FrameSerializer(PofSerializer()), FIRST)],
)
@pytest.mark.parametrize("ttl", [2000, -1])
def test_bulk_expiry_guard(serializer: Any, value: Any, ttl: int) -> None:
    values = {"b": value, "c": value}
    # Both a positive TTL and the never-expire sentinel take the unsafe v1 path.
    v1 = RequestFactoryV1("cache", 1, "", serializer, lambda: 1)
    with pytest.raises(ValueError, match="v1 put_all"):
        v1.put_all_request(values, ttl)
    for default in (None, 0):
        request = NamedCacheRequest()
        dispatcher: Any = v1.put_all_request(values, default)
        assert dispatcher._request.message.Unpack(request)
        bulk = PutAllRequest()
        assert request.message.Unpack(bulk)
        assert bulk.ttl == 0 and [e.value for e in bulk.entries] == [serializer.serialize(value)] * 2
    v0 = RequestFactory("cache", "", serializer).put_all_request(values, ttl)
    assert v0.ttl == ttl and [e.value for e in v0.entry] == [serializer.serialize(value)] * 2


def test_v1_empty_and_missing_are_distinct() -> None:
    factory = RequestFactoryV1("cache", 1, "", _FrameSerializer(PofSerializer()), lambda: 1)
    response = NamedCacheResponse()
    for present, value, expected in [(False, b"", None), (True, NULL.data, NULL)]:
        response.message.Pack(OptionalValue(present=present, value=value))
        get: Any = factory.get_request("key")
        get._next(response)
        get._done()
        assert get.result() == expected
    response.message.Pack(OptionalValue(present=True, value=b""))
    with pytest.raises(wire.FramingError):
        factory.get_request("key")._next(response)
    for value, expected in [(b"", None), (NULL.data, NULL), (FIRST.data, FIRST)]:
        response.message.Pack(BytesValue(value=value))
        put = factory.put_request("key", SECOND)
        put._next(response)
        put._done()
        assert put.result() == expected


def client(version: int, serializer: Any) -> Any:
    session = MagicMock(closed=False, scope="inventory")
    session._ready_enabled = True
    session._ready_timeout_seconds = 2
    session._wait_for_ready = AsyncMock()
    session.options.request_timeout_seconds = 3
    session._emitter = EventEmitter()
    cls = NamedCacheClientV1 if version else NamedCacheClient
    return cls("accounts", session, serializer, CacheOptions(default_expiry=500))


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [0, 1])
async def test_guards_before_dispatch(version: int) -> None:
    with pytest.raises(OperationNotSupportedError, match="POF session"):
        client(version, JSONSerializer()).encoded()
    cache = client(version, PofSerializer())
    view = cache.encoded()
    cache._events_manager._send = AsyncMock()
    if version:
        cache._stream_handler.send_proxy_request = AsyncMock()
    with pytest.raises(TypeError):
        await view.put_all({"a": FIRST, "b": FIRST.data})
    with pytest.raises(PofError):
        await view.get(FIRST)
    listener: MapListener[Any, Any] = MapListener()
    await cache.add_map_listener(listener)
    with pytest.raises(OperationNotSupportedError, match="full listeners"):
        await view.put("a", FIRST)
    await cache.remove_map_listener(listener)
    if version:
        cache._stream_handler.send_proxy_request.assert_not_called()
    else:
        cache._client_stub.put.assert_not_called()
        cache._client_stub.putAll.assert_not_called()
    await cache.release()
    with pytest.raises(RuntimeError, match="released"):
        await view.get("a")


@pytest.mark.asyncio
async def test_v0_wire_fields() -> None:
    cache = client(0, PofSerializer())
    view = cache.encoded()
    cache._client_stub.put = AsyncMock(return_value=BytesValue(value=FIRST.data))
    assert await view.put("a", SECOND) == FIRST
    request = cache._client_stub.put.await_args.args[0]
    assert (request.scope, request.format, request.ttl) == ("inventory", "pof", 500)
    assert (request.key, request.value) == (wire.encode("a"), SECOND.data)
    cache._client_stub.get = AsyncMock(
        side_effect=[OptionalValue(), OptionalValue(present=True, value=NULL.data), OptionalValue(present=True)]
    )
    assert await view.get("a") is None
    assert await view.get("a") == NULL
    with pytest.raises(wire.FramingError):
        await view.get("a")
    await cache.release()


@pytest.mark.asyncio
async def test_v1_request_uses_current_cache_id_and_typed_key() -> None:
    cache = client(1, PofSerializer())
    view = cache.encoded()
    cache.cache_id = 71

    async def send(proxy: Any) -> None:
        message = NamedCacheRequest()
        assert proxy.message.Unpack(message) and message.cacheId == 71
        put = PutRequest()
        assert message.message.Unpack(put)
        assert (put.key, put.value, put.ttl) == (wire.encode(wire.Int64(1)), FIRST.data, 100)
        result = NamedCacheResponse()
        result.message.Pack(BytesValue(value=NULL.data))
        observer = cache._stream_handler._observers[proxy.id]
        observer._next(result)
        observer._done()

    with patch.object(cache._stream_handler, "send_proxy_request", send):
        assert await view.put(wire.Int64(1), FIRST, 100) == NULL
    cache.cache_id = 0
    await cache.release()
