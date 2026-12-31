# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Exercise the entry-side check with independent writers and verify the backing data."""

import asyncio
from uuid import uuid4

from coherence import Extractors, Filters, Processors, Session, pof


async def view_mutations(session: Session, writer: Session, service: str) -> None:
    name = f"{service}-view-mutations-{uuid4().hex}"
    cache, peer = await session.get_cache(name), await writer.get_cache(name)
    n = pof.Int32 if session.format == "pof" else int
    identity = Extractors.identity()
    positive = Filters.greater(identity, n(0))
    try:
        for key, value in (("a", 7), ("b", 2), ("out", -1)):
            await peer.put(key, n(value))
        async with (
            asyncio.timeout(36),
            await cache.updating_view(positive) as left,
            await peer.updating_view(positive) as right,
        ):
            positive.value = n(100)
            # Both images hold a positive value. Precisely one writer can
            # consume that condition and make the other ineligible.
            wins = await asyncio.gather(left.put("a", n(-3)), right.put("a", n(-4)))
            assert sorted(wins) == [False, True], wins
            assert await peer.get("a") == n(-3 if wins[0] else -4)
            assert await left.put_all([("b", n(3)), ("out", n(9)), ("missing", n(12))]) == (True, False, False)
            assert (
                await peer.get("b") == n(3)
                and await peer.get("out") == n(-1)
                and not await peer.contains_key("missing")
            )
            assert not await left.remove("a")
            # Exercise both sides of the guard immediately after a peer write.
            await peer.put("a", n(9))
            assert await left.invoke("a", Processors.extract()) == n(9)
            await peer.put("a", n(-2))
            await left.invoke("a", Processors.conditional_put(Filters.always(), n(42)))
            assert await peer.get("a") == n(-2)
            update = Processors.conditional_put(Filters.always(), n(10)).and_then(Processors.extract())
            assert await left.invoke_all(update, keys=[]) == ()
            assert await peer.get("b") == n(3)
            rows = await left.invoke_all(update, keys=["out", "b", "missing"])
            assert [(r.key, r.value) for r in rows if r.value is not None] == [("b", [None, n(10)])], [
                (r.key, r.value) for r in rows
            ]
            assert await peer.get("out") == n(-1) and not await peer.contains_key("missing")
            await peer.put("c", n(5))
            rows = await left.invoke_all(update, filter=Filters.less(identity, n(6)))
            assert [(r.key, r.value) for r in rows] == [("c", [None, n(10)])], [(r.key, r.value) for r in rows]
            assert await peer.get("a") == n(-2) and await peer.get("c") == n(10)
            assert await left.clear(keys=[]) == ()
            assert await left.clear(filter=Filters.equals(Extractors.key(), "c")) == ("c",)
            assert await peer.get("b") == n(10) and not await peer.contains_key("c")
            assert await left.clear() == ("b",)
            assert await peer.size() == 2 and await peer.get("out") == n(-1)

        # Key-only guards can insert. Clear must still respect the key
        # guard when an explicit selection includes a nonmember.
        async with await cache.writable_view(Filters.equals(Extractors.key(), "inside")) as scoped:
            assert await scoped.put_all([("inside", n(6)), ("out", n(6))]) == (True, False)
            assert await scoped.clear(keys=["inside", "out"]) == ("inside",)
            assert not await peer.contains_key("inside") and await peer.get("out") == n(-1)
        await peer.put("nil", None)
        async with await cache.updating_view(Filters.present()) as present:
            assert await present.put("nil", n(7)) and await present.put("nil", None)
            assert await peer.contains_key("nil") and await peer.get("nil") is None
            assert await present.remove("nil") and not await present.remove("nil")

        await peer.put("west-null", None)
        await peer.put("west-old", n(31))
        rule = Filters.between(identity, n(1), n(10)).And(Filters.like(Extractors.key(), "west-%"))
        async with await cache.proposed_view(rule) as proposed:
            assert await proposed.put_all(
                {"west-new": n(1), "east-new": n(1), "west-old": n(10), "west-null": n(2)}
            ) == (True, False, True, True)
            assert not await peer.contains_key("east-new")
            assert await peer.get("west-old") == n(10) and await peer.get("west-null") == n(2)
            try:
                await proposed.put_all([("west-new", n(7)), ("west-old", n(11))])
                raise AssertionError("out-of-range proposal accepted")
            except ValueError:
                pass
            assert await peer.get("west-new") == n(1)
            await peer.put("west-old", n(40))
            assert not await proposed.remove("west-old")
            assert set(await proposed.clear()) == {"west-new", "west-null"}
            assert await peer.get("west-old") == n(40) and await peer.get("out") == n(-1)
        print(f"verified view mutations on v{session._protocol_version} {session.format} to {service}")
    finally:
        await cache.release()
        await peer.release()
