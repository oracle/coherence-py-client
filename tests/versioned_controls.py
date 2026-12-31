# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Check actual stored versions independently of the processor's return value."""

from typing import Any
from uuid import uuid4

from coherence import Filters
from coherence import Processors as P
from coherence import Session, pof
from tests.processor_controls import Item


async def versioned_controls(session: Session, peer: Session, service: str) -> None:
    name = f"{service}-versioned-{uuid4().hex}"
    cache: Any = await session.get_cache(name)
    observer: Any = await peer.get_cache(name)
    portable = session.format == "pof"
    number = pof.Int32 if portable else int

    def value(score: int, version: int) -> Any:
        return Item(score, version) if portable else {"@version": version, "score": score}

    try:
        empty = P.versioned_put_all({}, True, True)
        await observer.put("one", number(7))
        for op in (empty, P.conditional_put_all(Filters.always(), {})):
            assert await cache.invoke("one", op.and_then(P.extract())) == [None, number(7)]
            assert await observer.get("one") == number(7)
        write = empty.and_then(P.conditional_put(Filters.always(), number(8))).and_then(P.extract())
        assert await cache.invoke("one", write) == [None, None, number(8)]
        await observer.put("one", number(9))
        rows = await cache.invoke_all(write, keys=set())
        assert [r async for r in rows] == [] and await observer.get("one") == number(9)

        # The Java store does not have the test-only portable Versionable registration.
        if not portable or service == "pof":
            for bulk in (False, True):
                for current in (False, True):
                    key = f"{bulk}-{current}"

                    def proposal(score: int, version: int, insert: bool) -> Any:
                        target = value(score, version)
                        return (
                            P.versioned_put_all({key: target}, insert, current)
                            if bulk
                            else P.versioned_put(target, insert, current)
                        )

                    assert await cache.invoke(key, proposal(7, 1, False)) is None
                    assert not await observer.contains_key(key)
                    assert await cache.invoke(key, proposal(7, 1, True)) is None
                    assert await observer.get(key) == value(7, 2)
                    assert await cache.invoke(key, proposal(9, 1, True)) == (value(7, 2) if current else None)
                    assert await observer.get(key) == value(7, 2)
                    assert await cache.invoke(key, proposal(11, 2, False)) is None
                    assert await observer.get(key) == value(11, 3)
        assert await cache.get("one") == number(9)
        print(f"verified versioned proposals v{session._protocol_version} {session.format} to {service}")
    finally:
        await observer.release()
        await cache.release()
