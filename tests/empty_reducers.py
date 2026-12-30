# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Strict final-result checks for oracle/coherence#259."""

from typing import Any
from uuid import uuid4

from coherence import Aggregators, Extractors, Filters, Session, pof
from coherence.aggregator import CompositeAggregator
from coherence.extractor import MultiExtractor


async def empty_reducers(session: Session, service: str) -> None:
    cache: Any = await session.get_cache(f"{service}-empty-reducers-{uuid4().hex}")
    identity = Extractors.identity()
    single = Aggregators.reduce(identity)
    multi = Aggregators.reduce(MultiExtractor([identity, identity]))
    wrapped = Aggregators.priority(single)
    nested: CompositeAggregator[Any] = CompositeAggregator([wrapped, multi, Aggregators.count()])
    number = pof.Int32 if session.format == "pof" else int
    label = f"v{session._protocol_version} {session.format} to {service}"

    async def verify(selection: str, expected: dict[str, str], **selector: Any) -> None:
        pairs = {key: [value, value] for key, value in expected.items()}
        assert await cache.aggregate(single, **selector) == expected, selection
        assert await cache.aggregate(multi, **selector) == pairs, selection
        assert await cache.aggregate(wrapped, **selector) == expected, selection
        parts = await cache.aggregate(nested, **selector)
        assert parts == [expected, pairs, number(len(expected))], (selection, parts)
        assert type(parts[2]) is number
        print(f"verified reducers {selection} {label}", flush=True)

    try:
        await verify("empty-cache", {})
        await cache.put("key", "value")
        await verify("no-match", {}, filter=Filters.equals(identity, "absent"))
        await verify("empty-keys", {}, keys=set())
        await verify("populated", {"key": "value"}, keys={"key"})
        assert await cache.get("key") == "value"
        print(f"verified reducer reuse {label}", flush=True)
    finally:
        await cache.release()
