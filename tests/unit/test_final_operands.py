# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Malformed known operands fail locally after application serialization."""

import json
from typing import Any
from unittest.mock import MagicMock

import pytest

from coherence import Filters, Processors
from coherence.serialization import JSONSerializer
from tests.unit.test_pof_controls import factories

IDENTITY = {"@class": "extractor.IdentityExtractor"}
UPDATER = {"@class": "extractor.UniversalUpdater", "name": "n"}


def invalid() -> list[dict[str, Any]]:
    bad: list[dict[str, Any]] = []
    value: Any
    for name, field in (("NumberIncrementor", "increment"), ("NumberMultiplier", "multiplier")):
        for value in (None, False, "oops", [], IDENTITY, {"@class": "math.BigInt", "value": "1.5"}):
            bad.append({"@class": "processor." + name, field: value})
        bad.append({"@class": "processor." + name, field: 1, "manipulator": IDENTITY})
    for child in (None, IDENTITY, {"@class": "extractor.UniversalUpdater", "name": ""}):
        bad.append(
            {
                "@class": "processor.UpdaterProcessor",
                "updater": {"@class": "extractor.CompositeUpdater", "extractor": IDENTITY, "updater": child},
            }
        )
    for method_name, args in ((None, []), ("", []), ("  ", []), ("length", "bad")):
        bad.append({"@class": "processor.MethodInvocationProcessor", "methodName": method_name, "args": args})
    bad.extend(
        [
            {"@class": "processor.MethodInvocationProcessor", "methodName": "length", "mutator": None},
            {"@class": "processor.NumberIncrementor", "increment": 0, "postInc": 1},
            {"@class": "processor.NumberMultiplier", "multiplier": 0, "postMultiplication": "false"},
        ]
    )
    return bad


@pytest.mark.parametrize("version", [0, 1])
@pytest.mark.parametrize("nested", [False, True])
def test_encoded_known_operands_are_checked(version: int, nested: bool) -> None:
    codec = JSONSerializer()
    factory = factories(codec)[version]
    for node in invalid():
        if nested:
            node = {
                "@class": "processor.PriorityProcessor",
                "processor": {"@class": "processor.CompositeProcessor", "processors": [node]},
            }
        codec.serialize = MagicMock(return_value=b"\x15" + json.dumps(node).encode())  # type: ignore[method-assign]
        with pytest.raises(ValueError, match="JSON"):
            factory.invoke_request("a", Processors.nop())
        with pytest.raises(ValueError, match="JSON"):
            factory.invoke_all_request(Processors.nop(), keys=set())


@pytest.mark.parametrize(
    "operand",
    [
        0,
        -1,
        1.5,
        {"@class": "math.BigInt", "value": "+123"},
        {"@class": "math.BigDec", "value": "-1.25E+3"},
        {"@class": "application.Number", "value": None},
    ],
)
def test_zero_and_custom_numeric_operands_are_preserved(operand: Any) -> None:
    codec = JSONSerializer()
    for name, field in (("NumberIncrementor", "increment"), ("NumberMultiplier", "multiplier")):
        control = {"@class": "processor." + name, field: operand, "manipulator": None}
        assert codec.serialize_control(control) == codec.serialize(control)


def test_whole_value_operations_and_opaque_method_arguments() -> None:
    control: Any
    codec = JSONSerializer()
    for args in (None, [], [None, False, 0, "", {"@class": "processor.NumberIncrementor", "increment": None}]):
        control = {"@class": "processor.MethodInvocationProcessor", "methodName": "method", "args": args}
        assert codec.serialize_control(control) == codec.serialize(control)
    for control in (
        Processors.update(None, None),
        Processors.increment(None, 0),
        Processors.multiply("child.n", 0, True),
        Processors.conditional_put(Filters.always(), {"@class": "processor.NumberIncrementor"}),
        {"@class": "processor.UpdaterProcessor", "updater": {"@class": "application.Updater"}, "value": None},
    ):
        assert codec.serialize_control(control) == codec.serialize(control)


@pytest.mark.parametrize("version", [0, 1])
@pytest.mark.asyncio
async def test_rejected_operands_leave_a_warm_reader_untouched(version: int) -> None:
    from unittest.mock import AsyncMock

    from coherence.client import NamedCacheClient, NamedCacheClientV1
    from tests.unit.test_near_invalidation import options, session

    cache: Any = (NamedCacheClientV1 if version else NamedCacheClient)(
        "numbers", session(), JSONSerializer(), options()
    )
    cache._events_manager._send = AsyncMock()
    await cache._post_create()
    cache._get_remote = AsyncMock(return_value=7)
    try:
        assert await cache.get("a") == 7
        readiness = cache._session._wait_for_ready
        trap = MagicMock(side_effect=AssertionError("malformed operand reached readiness or transport"))
        cache._session._wait_for_ready = trap
        if version:
            cache._stream_handler.send_proxy_request = trap
        else:
            cache._client_stub.invoke = cache._client_stub.invokeAll = trap
        try:
            bad: Any = Processors.multiply("n", 0)
            bad.multiplier = "invalid"
            with pytest.raises(ValueError, match="numeric"):
                await cache.invoke("a", bad)
            with pytest.raises(ValueError, match="numeric"):
                await cache.invoke_all(Processors.nop().and_then(bad), keys={"a"})
            trap.assert_not_called()
        finally:
            cache._session._wait_for_ready = readiness
        assert await cache.get("a") == 7
        cache._get_remote.assert_awaited_once()
    finally:
        await cache.release()


@pytest.mark.parametrize("version", [0, 1])
@pytest.mark.parametrize("bulk", [False, True])
@pytest.mark.parametrize("format", ["json", "pof"])
@pytest.mark.asyncio
async def test_readiness_keeps_frozen_mutation_targets(version: int, bulk: bool, format: str) -> None:
    from unittest.mock import AsyncMock

    from google.protobuf.wrappers_pb2 import BytesValue

    from coherence.cache_service_messages_v1_pb2 import ExecuteRequest, NamedCacheRequest, NamedCacheResponse
    from coherence.client import NamedCacheClient, NamedCacheClientV1
    from coherence.common_messages_v1_pb2 import BinaryKeyAndValue
    from coherence.serialization import PofSerializer
    from tests.unit.test_near_invalidation import options, session

    codec = JSONSerializer() if format == "json" else PofSerializer()
    owner = session()
    owner.format = format
    cache: Any = (NamedCacheClientV1 if version else NamedCacheClient)("frozen", owner, codec, options())
    cache._events_manager._send = AsyncMock()
    await cache._post_create()
    cache._get_remote = AsyncMock(return_value="cached")
    # A mutable JSON key and a mutable outer selection exercise independent ownership.
    key: Any = {"id": "a"} if format == "json" else "a"
    selected = [key]
    original = codec.serialize_key(key)
    identity = codec._key_identity(original)
    other = codec._key_identity(codec.serialize_key("other"))
    sent: list[tuple[bytes, ...]] = []
    observer: Any = None

    async def ready() -> None:
        if isinstance(key, dict):
            key["id"] = "changed"
        selected.clear()
        if version:
            # Recovery may assign a different cache ID before readiness completes.
            cache.cache_id = cache._request_factory.cache_id = 29

    def register(target: Any) -> None:
        nonlocal observer
        observer = target

    def capture(request: Any) -> None:
        if version:
            named = NamedCacheRequest()
            assert request.message.Unpack(named) and named.cacheId == 29
            execute = ExecuteRequest()
            assert named.message.Unpack(execute)
            frames = tuple(execute.keys.keys.values) if bulk else (execute.keys.key,)
        else:
            frames = tuple(request.keys) if bulk else (request.key,)
        sent.append(frames)
        assert frames == (original,)
        assert identity not in cache._near_cache.storage
        assert other in cache._near_cache.storage

    async def send(request: Any) -> None:
        capture(request)
        if not bulk:
            response = NamedCacheResponse(cacheId=29)
            response.message.Pack(BinaryKeyAndValue(key=original, value=codec.serialize(None)))
            observer._next(response)
        observer._done()

    async def single(request: Any) -> BytesValue:
        capture(request)
        return BytesValue(value=codec.serialize(None))

    def many(request: Any) -> Any:
        capture(request)
        stream = MagicMock()
        stream.cancelled.return_value = False

        async def rows() -> Any:
            stream.add_done_callback.call_args.args[0](stream)
            if False:
                yield

        stream.__aiter__.side_effect = rows
        return stream

    try:
        assert await cache.get(key) == await cache.get("other") == "cached"
        owner._wait_for_ready = ready
        if version:
            cache._stream_handler.register_observer = register
            cache._stream_handler.deregister_observer = MagicMock()
            cache._stream_handler.send_proxy_request = send
        else:
            cache._client_stub.invoke = single
            cache._client_stub.invokeAll = many
        if bulk:
            assert [row async for row in await cache.invoke_all(Processors.nop(), keys=selected)] == []
        else:
            assert await cache.invoke(key, Processors.nop()) is None
        assert sent == [(original,)]
        assert identity not in cache._near_cache.storage and other in cache._near_cache.storage
    finally:
        await cache.release()
