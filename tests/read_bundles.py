# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Remote bundled reads on a private cache with a second session as writer."""

import asyncio
from typing import Any
from uuid import uuid4

from coherence import PofFrame, ReadResult, Session, pof
from tests.pof_types import NewAccount


async def read_bundles(session: Session, writer: Session, service: str) -> None:
    name = f"{service}-{uuid4().hex}"
    cache: Any = await session.get_cache(name)
    peer = await writer.get_cache(name)
    native = session.format == "pof"
    left, right = (pof.Int32(1), pof.Int64(1)) if native else (True, 1)
    try:
        async with asyncio.timeout(20):
            await peer.put(left, "left")
            await peer.put(right, "right")
            await peer.put("null", None)
            account = NewAccount("EUR", 2**32, "Ada")
            await peer.put(
                "account",
                account if native else {"@class": "account", "owner": "Ada", "balance": 2**32, "currency": "EUR"},
            )
            async with cache.read_bundler(max_size=6, delay_millis=5000) as reads:
                result = await asyncio.gather(
                    *(reads.get(k) for k in (left, right, "absent", "null", "account", "account"))
                )
                assert result[:4] == [
                    ReadResult(True, "left"),
                    ReadResult(True, "right"),
                    ReadResult(False, None),
                    ReadResult(True, None),
                ]
                first, second = result[4:]
                assert first.value == second.value == account, (first, second)
                first.value.owner = "edited"
                assert second.value == account
                assert await reads.get(left, metadata=(("x-read-test", "private"),)) == ReadResult(True, "left")
            assert reads.closed and await cache.get(right) == "right"
            if native:
                async with cache.encoded().read_bundler(max_size=3, delay_millis=5000) as raw:
                    found, null, missing = await asyncio.gather(raw.get(right), raw.get("null"), raw.get("absent"))
                    assert found.value == PofFrame(session._serializer.serialize("right"))
                    assert null == ReadResult(True, PofFrame(bytes.fromhex("1564")))
                    assert missing == ReadResult(False, None)
            async with cache.read_bundler(max_size=8, delay_millis=1) as fresh:
                assert await fresh.get(left) == ReadResult(True, "left")
                await peer.put(left, "new")
                assert await fresh.get(left) == ReadResult(True, "new")
                await cache.release()
                assert fresh.closed
            assert await peer.get(left) == "new"
            print(f"verified read bundles on v{session._protocol_version} {session.format} to {service}")
    finally:
        if cache.active:
            await cache.release()
        await peer.destroy()
