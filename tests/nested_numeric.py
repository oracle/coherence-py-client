# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Check path arithmetic against independent reads, including competing dotted keys."""

from typing import Any
from uuid import uuid4

from coherence import Filters, Processors, Session, pof
from coherence.extractor import CompositeUpdater, UniversalExtractor, UniversalUpdater


async def nested_arithmetic(session: Session, peer: Session, service: str) -> None:
    name = f"{service}-arithmetic-{uuid4().hex}"
    cache: Any = await session.get_cache(name)
    observer: Any = await peer.get_cache(name)
    n = pof.Int32 if session.format == "pof" else int

    def document(literal: bool = True) -> dict[str, Any]:
        value: dict[str, Any] = {"n": n(4), "child": {"n": n(2), "inner": {"n": n(3)}}}
        if literal:
            value.update({"child.n": n(8), "child.inner.n": n(16)})
        return value

    async def check(processor: Any, reply: int, expected: dict[str, Any]) -> None:
        await cache.put("one", document())
        assert await cache.invoke("one", processor) == n(reply)
        assert await observer.get("one") == expected

    try:
        async with await cache.near() as reader:
            for literal in (True, False):
                for build, operand, result in ((Processors.increment, 1, 3), (Processors.multiply, 3, 6)):
                    for old in (False, True):
                        value = document(literal)
                        await cache.put("one", value)
                        assert await reader.get("one") == value
                        action = build("child.n", n(operand), old)
                        assert await cache.invoke("one", action) == n(2 if old else result)
                        value["child"]["n"] = n(result)
                        assert await observer.get("one") == value
                        assert await reader.get("one") == value

        deep = document()
        deep["child"]["inner"]["n"] = n(5)
        await check(Processors.increment("child.inner.n", n(2)), 5, deep)
        deep["child"]["inner"]["n"] = n(6)
        await check(Processors.multiply("child.inner.n", n(2), True), 3, deep)

        dotted: CompositeUpdater[Any, Any] = CompositeUpdater(
            UniversalExtractor("child.n"), UniversalUpdater("child.n")
        )
        await check(Processors.increment(dotted, n(1)), 9, {**document(), "child.n": n(9)})
        await check(Processors.multiply(dotted, n(3), True), 8, {**document(), "child.n": n(24)})
        await check(Processors.increment("n", n(1), True), 4, {**document(), "n": n(5)})
        await check(Processors.multiply("n", n(2)), 8, {**document(), "n": n(8)})
        await check(Processors.increment("child.n", n(0)), 2, document())
        zero = document()
        zero["child"]["n"] = n(0)
        await check(Processors.multiply("child.n", n(0), True), 2, zero)

        await cache.put("one", n(4))
        assert await cache.invoke("one", Processors.increment(None, n(1), True)) == n(4)
        assert await observer.get("one") == n(5)
        assert await cache.invoke("one", Processors.multiply(None, n(2))) == n(10)
        assert await observer.get("one") == n(10)

        first = document()
        other = {**document(), "n": n(7)}
        await cache.put("one", first)
        await cache.put("other", other)
        rows = await cache.invoke_all(Processors.increment("child.n", n(1)), keys={"one"})
        assert [(row.key, row.value) async for row in rows] == [("one", n(3))]
        first["child"]["n"] = n(3)
        assert await observer.get("one") == first
        assert await observer.get("other") == other
        rows = await cache.invoke_all(Processors.multiply("child.n", n(2), True), filter=Filters.equals("n", n(4)))
        assert [(row.key, row.value) async for row in rows] == [("one", n(3))]
        first["child"]["n"] = n(6)
        assert await observer.get("one") == first
        assert await observer.get("other") == other

        chain = Processors.increment("child.n", n(1), True).and_then(Processors.multiply("child.n", n(2)))
        assert await cache.invoke("one", chain.and_then(Processors.extract("child.n"))) == [n(6), n(14), n(14)]
        first["child"]["n"] = n(14)
        assert await observer.get("one") == first
        assert await cache.invoke("one", Processors.increment("child.n", n(99)).when(Filters.never())) is None
        assert await observer.get("one") == first
        await cache.put("reuse", n(43))
        assert await cache.get("reuse") == await observer.get("reuse") == n(43)
        print(f"verified nested arithmetic v{session._protocol_version} {session.format} to {service}")
    finally:
        await observer.release()
        await cache.release()
