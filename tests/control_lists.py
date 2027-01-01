# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Caller list edits cannot widen an already constructed write guard."""

from typing import Any
from uuid import uuid4

from coherence import Aggregators as A
from coherence import Extractors, Filters, Processors, Session, pof
from coherence.aggregator import CompositeAggregator
from coherence.filter import AllFilter, AnyFilter


async def control_lists(session: Session, peer: Session, service: str) -> None:
    name = f"{service}-control-lists-{uuid4().hex}"
    cache: Any = await session.get_cache(name)
    observer: Any = await peer.get_cache(name)
    number = pof.Int32 if session.format == "pof" else int
    try:
        for cls in (AllFilter, AnyFilter):
            guards = [Filters.equals(Extractors.identity(), number(7))]
            original = Processors.conditional_put(cls(guards), number(99))
            guards[0] = Filters.always()
            derived = Processors.conditional_put(cls(guards), number(42))
            guards.clear()
            for processor, expected in ((original, (99, 31)), (derived, (42, 42))):
                await observer.put("a", number(7))
                await observer.put("b", number(31))
                async for _ in await cache.invoke_all(processor, filter=Filters.always()):
                    pass
                assert await observer.get("a") == number(expected[0])
                assert await observer.get("b") == number(expected[1])
        await observer.put("a", number(7))
        await observer.put("b", number(31))
        children = [A.count(), A.count()]
        original_aggregate = CompositeAggregator(children)
        children[1] = A.max(Extractors.identity())
        derived_aggregate = CompositeAggregator(children)
        children.clear()
        assert await cache.aggregate(original_aggregate) == [number(2), number(2)]
        assert await cache.aggregate(derived_aggregate) == [number(2), number(31)]
        assert await cache.size() == 2
        print(f"verified control lists v{session._protocol_version} {session.format} to {service}")
    finally:
        await observer.release()
        await cache.release()
