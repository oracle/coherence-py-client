# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Observe expiry from storage, with independent identification of the running proxy."""

from typing import Any
from uuid import uuid4

from coherence import CacheOptions, Options, PofFrame, Session, VerifiedV1Expiry, pof
from tests.pof_types import new_context

# Test harness only. These exact NamedCacheProxyProtocol implementations
# were verified against oracle/coherence#234 and #235 by the Go #254 controls.
_VERIFIED = {
    "fcae94be5a7e2ac14b00432b4df4ba3af0ef54c97e4975adead4f91648948b29",
    "950fbb199e28988059bf3fa1fdf4e88bb5d47fd09b3b5f84cbbc19e91de869a0",
}
_TTL = 120000


async def verified_expiry(session: Session, peer: Session, service: str, storage: Any, proxy: Any, port: int) -> None:
    version = session._protocol_version
    owner = session
    enabled = not version
    member = None
    if version:
        member, digest = proxy.request("expiry-peer", "EXPIRY-PEER").split()
        enabled = digest in _VERIFIED
        print(f"expiry witness {member} {digest} enabled={enabled}")
        if enabled:
            owner = await Session.create(
                Options(
                    address=f"127.0.0.1:{port}",
                    ser_format=session.format,
                    pof_context=new_context() if session.format == "pof" else None,
                    verified_v1_expiry=[VerifiedV1Expiry(member, bulk=True, conditional=True)],
                )
            )
            assert owner._protocol_version == 1
    try:
        for raw in ([False, True] if session.format == "pof" else [False]):
            name = f"{service}-{uuid4().hex}"
            source = await owner.get_cache(name, CacheOptions(default_expiry=_TTL))
            observer = await peer.get_cache(name)
            try:
                info = source.cache_service_info
                assert info.protocol_version == version
                assert info.bulk_expiry == info.conditional_expiry == enabled
                if enabled:
                    assert info.proxy_member_uuid == member
                await _verify(source.encoded() if raw else source, storage, observer, owner, name, raw, enabled)
                label = "encoded" if raw else session.format
                mode = "enabled" if enabled else "blocked"
                print(f"verified {mode} expiry on v{version} {label} to {service}")
            finally:
                await source.release()
                await observer.release()
    finally:
        if owner is not session:
            await owner.close()


async def _verify(
    cache: Any, storage: Any, observer: Any, session: Session, name: str, raw: bool, enabled: bool
) -> None:
    def value(n: int) -> Any:
        typed = pof.Int32(n) if session.format == "pof" else n
        return PofFrame(session._serializer.serialize(typed)) if raw else typed

    def check(key: str, expected: int | None, timed: bool = False) -> tuple[int, str]:
        now, expiry, result, frame = storage.request(f"stored {name} {key}", "STORED").split()
        assert result == ("null" if expected is None else str(expected)), (key, result, frame)
        if timed:
            assert _TTL - 30000 < int(expiry) - int(now) <= _TTL + 500, (key, expiry, now)
        else:
            assert int(expiry) == 0, (key, expiry)
        return int(expiry), frame

    await cache.put_if_absent("zero", value(1), ttl=0)
    await cache.put_all({"default": value(2)})
    check("zero", 1)
    check("default", 2)
    if not enabled:
        for ttl in (-1, _TTL):
            for op in (cache.put_if_absent("blocked", value(3), ttl), cache.put_all({"other": value(4)}, ttl)):
                try:
                    await op
                except ValueError as e:
                    assert "nonzero TTL" in str(e)
                else:
                    raise AssertionError("unexpected expiry permission")
        assert not await observer.contains_key("blocked") and not await observer.contains_key("other")
        return
    await cache.put_all({"positive": value(42), "zero": value(43)}, ttl=_TTL)
    original = check("positive", 42, True)
    check("zero", 43, True)
    assert await cache.put_if_absent("positive", value(7), ttl=-1) == value(42)
    assert check("positive", 42, True) == original
    await cache.put_all({"never": value(4)}, ttl=-1)
    check("never", 4)
    await cache.put_if_absent("forever", value(5), ttl=-1)
    check("forever", 5)
    assert await cache.put_if_absent("inherited", value(6)) is None
    check("inherited", 6, True)
    await observer.put("mapped", None)
    check("mapped", None)
    await cache.put_if_absent("mapped", value(7), ttl=_TTL)
    check("mapped", 7, True)
    async with cache.write_bundler(max_size=1, delay_millis=10) as batch:
        await batch.put("shared", value(8), _TTL)
        await batch.put("private", value(9), _TTL, metadata=(("x-write-test", "private"),))
    check("shared", 8, True)
    check("private", 9, True)
    assert await observer.get("positive") == (pof.Int32(42) if session.format == "pof" else 42)
