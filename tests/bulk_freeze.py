# Copyright (c) 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Application value encoding cannot change an admitted bulk write's entries."""

from typing import Any
from unittest.mock import patch
from uuid import uuid4

from coherence import Session, pof


async def bulk_freeze(session: Session, peer: Session, service: str) -> None:
    name = f"{service}-bulk-freeze-{uuid4().hex}"
    cache: Any = await session.get_cache(name)
    observer: Any = await peer.get_cache(name)
    number = pof.Int32 if session.format == "pof" else int
    sentinel = object()
    serializer = cache._serializer
    encode = serializer.serialize
    try:
        for change in ("none", "replace", "delete", "append", "clear", "reorder"):
            await observer.clear()
            entries = {"a": sentinel, "b": number(7), "null": None}
            calls = 0

            def serialize(value: Any) -> bytes:
                nonlocal calls
                if value is not sentinel:
                    return encode(value)
                calls += 1
                if change == "replace":
                    entries["b"] = number(99)
                elif change == "delete":
                    del entries["b"]
                    entries["other"] = number(99)
                elif change == "append":
                    entries["other"] = number(99)
                elif change == "clear":
                    entries.clear()
                elif change == "reorder":
                    entries["b"] = entries.pop("b")
                return encode(number(11))

            with patch.object(serializer, "serialize", serialize):
                await cache.put_all(entries)
            assert calls == 1
            assert await observer.get("a") == number(11)
            assert await observer.get("b") == number(7)
            assert await observer.contains_key("null")
            assert await observer.get("null") is None
            assert not await observer.contains_key("other")
            assert await observer.size() == 3
        await cache.put_all({})
        await cache.put("reuse", number(123))
        assert await observer.get("reuse") == number(123)
        print(f"verified bulk freezing v{session._protocol_version} {session.format} to {service}")
    finally:
        await observer.release()
        await cache.release()
