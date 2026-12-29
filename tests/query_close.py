# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Early exit and reuse of the same cache and session across both transports."""

import asyncio
from collections import Counter
from contextlib import aclosing
from uuid import uuid4

from coherence import QueryIterator, Session


async def query_close(session: Session, service: str) -> None:
    cache = await session.get_cache(f"{service}-{uuid4().hex}")
    data = {"a": "same", "b": "same", "c": None}
    try:
        assert [k async for k in await cache.keys(by_page=True)] == []
        assert [e async for e in await cache.entries(by_page=True)] == []
        for key, value in data.items():
            await cache.put(key, value)
        for paged in (False, True):
            for operation in ("entries", "keys", "values"):
                query = getattr(cache, operation)
                for consume in (False, True):
                    async with aclosing(await query(by_page=paged)) as rows:
                        assert isinstance(rows, QueryIterator)
                        if consume:
                            await anext(rows)
                    await rows.aclose()
                    assert [item async for item in rows] == []
                    assert await asyncio.wait_for(cache.get("b"), 5) == "same"
                result = [item async for item in await query(by_page=paged)]
                if operation == "entries":
                    assert len(result) == len(data) and {e.key: e.value for e in result} == data
                elif operation == "keys":
                    assert sorted(result) == sorted(data)
                else:
                    assert Counter(result) == Counter(data.values()), result
        print(f"verified query close on v{session._protocol_version} {session.format} to {service}")
    finally:
        await cache.release()
