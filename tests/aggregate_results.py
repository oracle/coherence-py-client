# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Live aggregate rows on matching and converting storage services."""

from typing import Any
from uuid import uuid4

from coherence import Aggregators as A
from coherence import Extractors, Session, pof


async def aggregate_results(session: Session, service: str) -> None:
    cache: Any = await session.get_cache(f"{service}-reduce-{uuid4().hex}")
    native = session.format == "pof"
    number = pof.Int32 if native else int
    identity = Extractors.identity()
    reduce = A.reduce(identity)
    run = cache.aggregate
    try:
        # Two separate writes. A caller's Python dictionary would already have merged True and 1.
        a, b = (pof.Int32(1), pof.Int64(1)) if native else (True, 1)
        await cache.put(a, number(7))
        await cache.put(b, number(42))
        for agent in (reduce, A.priority(reduce), A.count().and_then(reduce)):
            if native:
                result = await run(agent)
                assert (result[1] if isinstance(result, list) else result) == {a: number(7), b: number(42)}
            else:
                try:
                    await run(agent)
                except ValueError as error:
                    assert "colliding" in str(error)
                else:
                    raise AssertionError("Colliding JSON keys escaped aggregate decoding")
        for k, v in ((a, 7), (b, 42)):
            result = await run(reduce, keys={k})
            assert result == {k: number(v)} and type(next(iter(result))) is type(k)
            assert await cache.get(k) == number(v)
        await cache.clear()
        await cache.put("nil", None)
        await cache.put("seven", number(7))
        assert await run(reduce) == {"nil": None, "seven": number(7)}
        assert await run(A.group_by(identity, A.count())) == {None: number(1), number(7): number(1)}
        await cache.clear()
        if not native:
            await cache.put(2**53, 7)
            await cache.put(2**53 + 1, 42)
            assert await run(reduce) == {2**53: 7, 2**53 + 1: 42}
        else:
            assert await run(reduce) == {}
        assert await run(A.count()) == number(0 if native else 2)
        print(f"verified aggregate result v{session._protocol_version} {session.format} to {service}")
    finally:
        await cache.release()
