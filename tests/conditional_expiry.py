# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Verify conditional writes against an independent session and the backing entry's absolute expiry."""

from typing import Any
from uuid import uuid4

from coherence import CacheOptions, Session, pof


async def conditional_expiry(session: Session, peer: Session, service: str, storage: Any) -> None:
    name = f"{service}-{uuid4().hex}"
    version = session._protocol_version
    number = pof.Int32 if session.format == "pof" else int
    ttl = 60000
    cache = await session.get_cache(name, CacheOptions(default_expiry=ttl))
    observer = await peer.get_cache(name)

    def expiry(key: str) -> int:
        now, expires = map(int, storage.request(f"expiry {name} {key}", "EXPIRY").split())
        if expires > 0:
            assert 0 < expires - now <= ttl + 500, (now, expires)
        return expires

    try:
        await observer.put("existing", number(7), ttl=ttl)
        existing = expiry("existing")
        assert existing > 0
        await observer.put("mapped", None)
        assert await observer.contains_key("mapped") and await observer.get("mapped") is None
        if version:
            for key in ("absent", "existing", "mapped"):
                for requested in (None, ttl, -1):
                    try:
                        await cache.put_if_absent(key, number(13), ttl=requested)
                    except ValueError as error:
                        assert "v1 put_if_absent" in str(error)
                    else:
                        raise AssertionError("Expected nonzero conditional expiry to be rejected")
            assert not await observer.contains_key("absent")
            assert await observer.contains_key("mapped") and await observer.get("mapped") is None
            assert expiry("mapped") == 0
        else:
            assert await cache.put_if_absent("inherited", number(11)) is None
            assert await observer.get("inherited") == number(11) and expiry("inherited") > 0
            assert await cache.put_if_absent("never", number(12), ttl=-1) is None
            assert await observer.get("never") == number(12) and expiry("never") == 0
            assert await cache.put_if_absent("existing", number(13), ttl=-1) == number(7)
        assert await observer.get("existing") == number(7) and expiry("existing") == existing

        # Explicit zero overrides the handle default. A mapped null is replaceable.
        assert await cache.put_if_absent("absent", number(21), ttl=0) is None
        assert await cache.put_if_absent("existing", number(21), ttl=0) == number(7)
        assert await cache.put_if_absent("mapped", number(21), ttl=0) is None
        for key in ("absent", "mapped"):
            assert await observer.get(key) == number(21) and expiry(key) == 0
        assert await observer.get("existing") == number(7) and expiry("existing") == existing
        print(f"verified conditional expiry on v{version} {session.format} to {service}")
    finally:
        await cache.release()
        await observer.release()
