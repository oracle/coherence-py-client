# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.
"""One complete filtered result ordered with Java scalar and callback semantics."""

from typing import Any
from uuid import uuid4

from coherence import Extractors, Filters, Session


async def ordered_query(session: Session, peer: Session, service: str) -> None:
    name = f"{service}-ordered-{uuid4().hex}"
    cache: Any = await session.get_cache(name)
    observer: Any = await peer.get_cache(name)
    source = {"z": "same", "b": "\ue000", "n": None, "a": "\U00010000", "c": "same"}
    try:
        for key, value in source.items():
            await observer.put(key, value)
        for reverse, expected in ((False, ["n", "c", "z", "a", "b"]), (True, ["b", "a", "c", "z", "n"])):
            result = await cache.entries_by(Extractors.identity(), reverse=reverse, max_entries=10, max_bytes=10000)
            assert [r.key for r in result] == expected
        tied = await cache.entries_ordered(Filters.always(), lambda a, b: 0, max_entries=10, max_bytes=10000)
        assert [r.key for r in tied] == sorted(source)
        selected = await cache.entries_by(
            Extractors.key(), Filters.for_keys(Filters.always(), ["z", "n"]), max_entries=2, max_bytes=1000
        )
        assert [(r.key, r.value) for r in selected] == [("n", None), ("z", "same")]
        for key, value in source.items():
            assert await observer.contains_key(key) and await observer.get(key) == value
        assert await cache.entries_ordered(Filters.never(), max_entries=1, max_bytes=1) == ()
        print(f"verified complete ordering v{session._protocol_version} {session.format} to {service}")
    finally:
        await observer.release()
        await cache.release()
