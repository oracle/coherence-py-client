# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Qualification follows the actual v1 CacheService Init and expires with that stream."""

import asyncio
from typing import Any
from unittest.mock import patch

import pytest

from coherence import CacheOptions, Options, VerifiedV1Expiry
from coherence import cache_service_messages_v1_pb2 as pb
from coherence._messaging import pack
from coherence.client import NamedCacheClientV1
from coherence.common_messages_v1_pb2 import Complete
from coherence.proxy_service_messages_v1_pb2 import InitResponse
from coherence.serialization import JSONSerializer
from tests.unit.test_messaging import Wire
from tests.unit.test_near_invalidation import session

_A = bytes(range(32))
_B = bytes(range(32, 64))


def test_qualification_is_explicit() -> None:
    for value in ("", "ff", "x" * 64, "0" * 64, "0x" + _A.hex(), _A, None, 7):
        with pytest.raises(ValueError):
            VerifiedV1Expiry(value, bulk=True)  # type: ignore[arg-type]
    for flags in ({}, {"conditional": 1}, {"bulk": "no"}):
        with pytest.raises(ValueError):
            VerifiedV1Expiry(_A.hex(), **flags)  # type: ignore[arg-type]
    record = VerifiedV1Expiry(_A.hex().upper(), bulk=True)
    assert record.proxy_member_uuid == _A.hex()
    for bad in ([], [record, VerifiedV1Expiry(_A.hex(), conditional=True)], [_A.hex()]):
        with pytest.raises(ValueError):
            Options(verified_v1_expiry=bad)  # type: ignore[arg-type]
    members = [record]
    options = Options(verified_v1_expiry=members)
    members.clear()
    assert options.verified_v1_expiry == (record,)


def _cache() -> Any:
    owner = session()
    owner.options = Options(
        verified_v1_expiry=[VerifiedV1Expiry(_A.hex(), bulk=True), VerifiedV1Expiry(_B.hex(), conditional=True)]
    )
    return NamedCacheClientV1("orders", owner, JSONSerializer(), CacheOptions(default_expiry=500))


def _init(member: bytes) -> InitResponse:
    # Client UUID and numeric member ID stay constant across different proxies.
    return InitResponse(protocolVersion=1, proxyMemberUuid=member, uuid=_A, proxyMemberId=7, version="27.01")


async def _connect(cache: Any, member: bytes) -> Wire:
    wire = Wire()
    stream = cache._stream_handler
    stream._proxy_stub.subChannel.return_value = wire
    opening = asyncio.create_task(stream._ensure_stream())
    init = await wire.sent.get()
    wire.respond(init.id, init=_init(member))
    assert await opening is wire
    return wire


@pytest.mark.asyncio
async def test_independent_flags_change_on_reconnect() -> None:
    cache = _cache()
    try:
        async with asyncio.timeout(3):
            for member in (_A, _B, b"", _A[:-1], bytes(32), b"x" * 32):
                wire = await _connect(cache, member)
                info = cache.cache_service_info
                assert info.bulk_expiry == (member == _A)
                assert info.conditional_expiry == (member == _B)
                if not info.bulk_expiry:
                    with pytest.raises(ValueError, match="v1 put_all"):
                        await cache.put_all({"k": 1}, -1)
                if not info.conditional_expiry:
                    with pytest.raises(ValueError, match="v1 put_if_absent"):
                        await cache.put_if_absent("k", 1)
                assert wire.sent.empty()
                # Zero remains legal on every stream.
                pending = asyncio.create_task(cache.put_all({"k": 1}))
                req = await wire.sent.get()
                body = pb.NamedCacheRequest()
                values = pb.PutAllRequest()
                assert req.message.Unpack(body) and body.message.Unpack(values) and values.ttl == 0
                wire.respond(req.id, complete=Complete())
                await pending
                cache._stream_handler._retire()
                assert not cache.cache_service_info.bulk_expiry and not cache.cache_service_info.conditional_expiry
    finally:
        await cache.release()
    with pytest.raises(RuntimeError, match="closed"):
        _ = cache.cache_service_info


@pytest.mark.asyncio
@pytest.mark.parametrize("member", [_A, _B])
async def test_no_transfer_of_permission_across_init(member: bytes) -> None:
    cache = _cache()
    stream = cache._stream_handler
    try:
        async with asyncio.timeout(3):
            old = await _connect(cache, _A)
            factory = cache._request_factory
            for ttl in (-2, 2**31, True):
                with pytest.raises(ValueError):
                    await cache.put_all({"k": 1}, ttl)
            admitted = factory.put_all_request({"k": 1}, 1000)
            stream._retire()
            new = await _connect(cache, member)
            with pytest.raises(ConnectionError, match="qualification changed"):
                await admitted.dispatch(stream)
            assert old.sent.empty() and new.sent.empty() and not stream._observers
    finally:
        await cache.release()


@pytest.mark.asyncio
async def test_recheck_after_codec_and_waiting_for_write_lock() -> None:
    cache = _cache()
    stream = cache._stream_handler
    try:
        async with asyncio.timeout(3):
            wire = await _connect(cache, _B)
            permission = cache.cache_service_info
            original = cache._serializer.serialize

            def lose_permission(value: Any) -> bytes:
                stream._expiry = type(permission)._v1(_A, cache.session.options.verified_v1_expiry)
                return original(value)

            with patch.object(cache._serializer, "serialize", lose_permission):
                with pytest.raises(ConnectionError, match="during serialization"):
                    await cache.put_if_absent("k", 1)
            stream._expiry = permission
            async with stream._write_lock:
                pending = asyncio.create_task(cache.put_if_absent("k", 1))
                while not stream._observers:
                    await asyncio.sleep(0)
                lose_permission(1)
            with pytest.raises(ConnectionError, match="before dispatch"):
                await pending
            assert not stream._observers and wire.sent.empty()
    finally:
        await cache.release()


@pytest.mark.asyncio
async def test_metadata_write_uses_private_handshake() -> None:
    cache = _cache()
    try:
        async with asyncio.timeout(3), cache.write_bundler(max_size=1, delay_millis=1) as batch:
            shared = await _connect(cache, _A)
            with patch("coherence.bundle.ProxyServiceStub") as stub:
                private = Wire()
                stub.return_value.subChannel.return_value = private
                pending = asyncio.create_task(batch.put("key", 1, metadata=(("x-id", "private"),)))
                init = await private.sent.get()
                private.respond(init.id, init=_init(_B))
                ensure = await private.sent.get()
                private.respond(ensure.id, message=pack(pb.NamedCacheResponse(cacheId=7)))
                private.respond(ensure.id, complete=Complete())
                with pytest.raises(ValueError, match="v1 put_all"):
                    await pending
                assert shared.sent.empty() and private.sent.empty() and private.cancelled
    finally:
        await cache.release()
