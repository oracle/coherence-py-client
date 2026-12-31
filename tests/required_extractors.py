# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Keep optional identity extraction distinct from malformed processor and index definitions."""

from typing import Any
from uuid import uuid4

from coherence import Extractors, Processors, Session, pof


async def required_extractors(session: Session, peer: Session, service: str) -> None:
    name = f"{service}-extractor-{uuid4().hex}"
    cache: Any = await session.get_cache(name)
    observer: Any = await peer.get_cache(name)
    value = pof.Int32(7) if session.format == "pof" else 7
    try:
        await observer.put("one", value)
        assert await cache.invoke("one", Processors.extract()) == value
        index = Extractors.identity()
        await cache.add_index(index)
        try:
            assert await cache.invoke("one", Processors.priority(Processors.extract(index))) == value
        finally:
            await cache.remove_index(index)
        assert await observer.get("one") == value
        print(f"verified required extractors v{session._protocol_version} {session.format} to {service}")
    finally:
        await observer.release()
        await cache.release()
