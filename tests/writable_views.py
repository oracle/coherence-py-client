# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Independent writers verify that key guards and mutations execute on the server together."""

import asyncio
from typing import Any
from uuid import uuid4

from coherence import Extractors, Filters, Session, ViewStatus, pof
from tests.pof_types import Key


async def writable_views(session: Session, writer: Session, service: str) -> None:
    name = f"{service}-writable-{uuid4().hex}"
    cache, peer = await session.get_cache(name), await writer.get_cache(name)
    number = pof.Int32 if session.format == "pof" else int
    inside = "inside"
    outside = "outside"
    predicate = Filters.equals(Extractors.key(), inside)

    async def check(present: bool, value: Any = None) -> None:
        assert await peer.contains_key(inside) is present
        current = await peer.get(inside)
        assert type(current) is type(value) and current == value
        async with asyncio.timeout(6):
            while True:
                await view.wait_ready()
                observed = await view.get(inside)
                if (
                    await view.contains_key(inside) is present
                    and type(observed) is type(value)
                    and observed == value
                    and await view.size() == int(present)
                ):
                    break
                await asyncio.sleep(0.01)

    try:
        await peer.put(outside, number(42))
        async with asyncio.timeout(32), await cache.writable_view(predicate) as view:
            predicate.value = outside
            assert not await view.put(outside, number(17))
            assert not await view.remove(outside)
            assert await peer.get(outside) == number(42)
            assert not await view.remove(inside)
            for value in (number(0), False, "", None):
                assert await view.put(inside, value)
                await check(True, value)
            assert await view.remove(inside)
            await check(False)
            assert not await view.remove(inside)

            # Racing removes cannot both observe and remove the same entry.
            await peer.put(inside, number(7))
            guarded, previous = await asyncio.gather(view.remove(inside), peer.remove(inside))
            assert (guarded, previous) in [(True, None), (False, number(7))]
            await check(False)
            assert await view.put(inside, number(9))
            accepted, _ = await asyncio.gather(view.put(inside, number(11)), peer.put(inside, number(12)))
            assert accepted
            winner = await peer.get(inside)
            assert winner in (number(11), number(12))
            await check(True, winner)

            cache._events_manager._disconnect()
            assert view.status == ViewStatus.RECOVERING
            await peer.put(inside, number(13))
            await cache._events_manager._reconnect()
            await check(True, number(13))
            assert not await view.remove(outside)
            assert await view.remove(inside)
            await check(False)
        assert view.status == ViewStatus.CLOSED and await peer.get(outside) == number(42)
        # Boxed numbers that compare equal locally can be different Java keys.
        first, second = (pof.Int32(1), pof.Int64(1)) if session.format == "pof" else (True, 1)
        await peer.put(second, number(42))
        async with await cache.writable_view(Filters.equals(Extractors.key(), first)) as typed:
            assert await typed.put(first, number(1))
            assert not await typed.put(second, number(2))
            assert not await typed.remove(second)
            assert await peer.get(second) == number(42)
            async with asyncio.timeout(6):
                while await typed.get(first) != number(1):
                    await asyncio.sleep(0.01)
            assert await typed.size() == 1 and not await typed.contains_key(second)
        if session.format == service == "pof":
            await peer.clear()
            key = Key(2**53 + 1, "west")
            path = Extractors.pof(1, pof.Int64).from_key()
            guard = Filters.equals(path, pof.Int64(key.id)).And(Filters.equals(Extractors.key("tenant"), "west"))
            async with await cache.writable_view(guard) as records:
                assert await records.put(key, "new")
                assert not await records.put(Key(2**53, "west"), "wrong id")
                assert not await records.put(Key(key.id, "east"), "wrong tenant")
                assert await peer.get(key) == "new" and await peer.size() == 1
                assert await records.remove(key)
                assert not await peer.contains_key(key)
        assert not cache._events_manager._filter_map
    finally:
        await cache.release()
        await peer.release()
    print(f"verified writable view on v{session._protocol_version} {session.format} to {service}")
