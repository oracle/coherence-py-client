# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Java-side readback of explicit bean access, including a distinct is-prefixed leaf."""

from typing import Any
from uuid import uuid4

from coherence import Processors as P
from coherence import Session, pof
from coherence.processor import PropertyManipulator


async def bean_paths(session: Session, storage: Any, service: str) -> None:
    name = f"{service}-bean-{uuid4().hex}"
    cache: Any = await session.get_cache(name)
    n = pof.Int32 if session.format == "pof" else int

    def read(op: str = "read") -> str:
        return str(storage.request(f"bean {name} {op}", "BEAN"))

    try:
        assert read("seed") == "4 2 3"
        if service == "java":
            path = PropertyManipulator("Value.Value")
            assert await cache.invoke("a", P.multiply(path, n(2), True)) == n(3)
            assert read() == "4 2 6"
            assert await cache.invoke("a", P.increment(path, n(1))) == n(7)
            assert read() == "4 2 7"
        else:
            child = PropertyManipulator("Child.Score")
            leaf = PropertyManipulator("Child.Child.Score", True)
            assert await cache.invoke("a", P.multiply(child, n(3), True)) == n(2)
            assert read() == "4 6 3"
            assert await cache.invoke("a", P.increment(leaf, n(1), True)) == n(13)
            assert read() == "4 6 14"
            assert await cache.invoke("a", P.increment(PropertyManipulator("Score"), n(1))) == n(5)
            assert read() == "5 6 14"
        print(f"verified bean paths v{session._protocol_version} {session.format} to {service}")
    finally:
        await cache.release()
