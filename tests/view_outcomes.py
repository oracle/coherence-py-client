# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Observe guarded view outcomes and mode replacements independently on storage."""

import asyncio
from typing import Any
from uuid import uuid4

from coherence import Extractors as X
from coherence import Filters as F
from coherence import Session, ViewWriteResult, pof
from tests.processor_controls import Item


async def view_outcomes(session: Session, peer: Session, service: str) -> None:
    name = f"{service}-outcomes-{uuid4().hex}"
    cache: Any = await session.get_cache(name)
    remote: Any = await peer.get_cache(name)
    portable = session.format == "pof"
    n = pof.Int32 if portable else int
    identity = X.identity()
    try:
        async with await cache.writable_view(F.equals(X.key(), "a")) as view:
            absent = ViewWriteResult(False, False, None)
            assert await view.put_returning("foreign", n(7)) == absent
            assert not await remote.contains_key("foreign")
            assert await view.put_returning("a", None) == ViewWriteResult(True, False, None)
            assert await remote.contains_key("a") and await remote.get("a") is None
            assert await view.put_returning("a", n(7)) == ViewWriteResult(True, True, None)
            assert await remote.get("a") == n(7)
            assert await view.remove_returning("a") == ViewWriteResult(True, True, n(7))
            assert await view.remove_returning("a") == absent and not await remote.contains_key("a")
        await remote.put("b", n(-1))
        async with await cache.updating_view(F.greater(identity, n(0))) as current:
            assert await current.put_returning("b", n(1)) == absent
            assert await remote.get("b") == n(-1)
        allowed = F.is_in(identity, {n(1), n(3)}).Or(F.equals(identity, n(5)))
        async with await cache.proposed_view(allowed) as proposed:
            assert await proposed.put_returning("b", n(1)) == ViewWriteResult(True, False, None)
            assert await proposed.put_returning("b", n(3)) == ViewWriteResult(True, True, n(1))
            assert await proposed.put("b", n(5), ttl=60000)
            assert await remote.get("b") == n(5)
            assert await proposed.put_all([("b", n(1)), ("c", n(3))], ttl=-1) == (True, True)
            assert await remote.get("c") == n(3)
            proposed.make_read_only()
            async with await proposed.to_keys() as keys:
                assert set(await keys.snapshot()) == {"b", "c"}
                async with await keys.to_values() as full:
                    assert (await full.lookup("c")).value == n(3)
                    await remote.put("b", n(5))
                    async with asyncio.timeout(6):
                        while await full.get("b") != n(5):
                            await asyncio.sleep(0.02)
        if not portable or service == "pof":
            await remote.clear()
            field = X.pof(0, pof.Int32) if portable else X.extract("score")
            check = F.greater(field, n(2))

            def record(score: int) -> Any:
                return Item(score, 1) if portable else {"score": score, "label": "unchanged"}

            async with await cache.proposed_view(check, record=True) as products:
                assert await products.put("d", record(4))
                assert await remote.get("d") == record(4)
                assert await products.put_returning("d", record(5)) == ViewWriteResult(True, True, record(4))
                try:
                    await products.put_all([("d", record(6)), ("e", record(2))])
                    raise AssertionError("Rejected record reached storage")
                except ValueError:
                    pass
                assert not await remote.contains_key("e") and await remote.get("d") == record(5)
                assert await products.put("d", record(7), ttl=60000)
                assert await remote.get("d") == record(7)
        print(f"verified view outcomes v{session._protocol_version} {session.format} to {service}")
    finally:
        await cache.release()
        await remote.release()
