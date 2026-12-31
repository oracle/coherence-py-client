# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Exercise valid guards only. Malformed controls are covered with mock transports."""

from typing import Any
from uuid import uuid4

from coherence import Filters, Processors, Session, pof


async def conditional_guards(session: Session, peer: Session, service: str) -> None:
    name = f"{service}-guards-{uuid4().hex}"
    cache: Any = await session.get_cache(name)
    observer: Any = await peer.get_cache(name)
    number = pof.Int32 if session.format == "pof" else int

    async def check(key: str, expected: Any) -> None:
        assert await observer.contains_key(key)
        actual = await observer.get(key)
        assert type(actual) is type(expected) and actual == expected

    try:
        await cache.put("b", number(31))
        for operand in (number(0), False, "", None):
            assert await cache.invoke("a", Processors.conditional_put(Filters.always(), operand)) is None
            result = await cache.invoke("a", Processors.conditional_remove(Filters.never(), True))
            assert type(result) is type(operand) and result == operand
            await check("a", operand)

        for predicate, a, b in ((Filters.any([]), None, number(31)), (Filters.all([]), number(0), number(0))):
            action = Processors.conditional_put(predicate, number(0))
            rows = await cache.invoke_all(action, keys={"a", "b"})
            assert [row async for row in rows] == []
            await check("a", a)
            await check("b", b)
        await cache.put("reuse", number(43))
        await check("reuse", number(43))
        print(f"verified conditional guards v{session._protocol_version} {session.format} to {service}")
    finally:
        await observer.release()
        await cache.release()
