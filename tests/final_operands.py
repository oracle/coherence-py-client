# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Zero arithmetic and nullable updates retain their native semantics."""

from typing import Any
from uuid import uuid4

from coherence import Processors, Session, pof
from coherence.extractor import CompositeUpdater, UniversalExtractor, UniversalUpdater


async def final_operands(session: Session, peer: Session, service: str) -> None:
    name = f"{service}-operands-{uuid4().hex}"
    cache: Any = await session.get_cache(name)
    observer: Any = await peer.get_cache(name)
    n = pof.Int32 if session.format == "pof" else int
    try:
        await observer.put("a", n(7))
        assert await cache.invoke("a", Processors.increment(None, n(0), True)) == n(7)
        assert await observer.get("a") == n(7)
        assert await cache.invoke("a", Processors.multiply(None, n(0))) == n(0)
        assert await observer.get("a") == n(0)
        for value in (n(0), False, "", None):
            await observer.put("a", {"child": {"n": n(7)}})
            updater: Any = CompositeUpdater(UniversalExtractor("child"), UniversalUpdater("n"))
            assert await cache.invoke("a", Processors.update(updater, value)) is True
            actual = await observer.get("a")
            # JSON JsonObject readback omits null-valued properties.
            expected = {} if value is None and session.format == "json" else {"n": value}
            assert actual == {"child": expected}, (value, actual)
            assert await observer.invoke("a", Processors.extract("child.n")) == value
        if session.format == "json":
            for value in (0, None):
                assert await cache.invoke("a", Processors.update(None, value)) is True
                assert await observer.contains_key("a") and await observer.get("a") == value
        await cache.put("reuse", n(43))
        assert await observer.get("reuse") == n(43)
        print(f"verified final operands v{session._protocol_version} {session.format} to {service}")
    finally:
        await observer.release()
        await cache.release()
