# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Filtered streams on all releases and server navigation on qualified proxies."""

import hashlib
import os
from contextlib import aclosing
from pathlib import Path
from uuid import uuid4
from zipfile import ZipFile

from coherence import Extractors, Filters, Session, pof
from coherence.comparator import SafeComparator


def has_numbered_pages(deps: str) -> bool:
    # Same tested Netty service as JS #287. Test selection only, never infer support from a version.
    name = "com/oracle/coherence/grpc/proxy/NettyNamedCacheService.class"
    for jar in deps.split(os.pathsep):
        if Path(jar).name.startswith("coherence-grpc-proxy-"):
            with ZipFile(jar) as archive:
                if name in archive.namelist():
                    digest = hashlib.sha256(archive.read(name)).hexdigest()
                    return digest == "c7c6f81c4ae5db4e6d471d14d7be767987a12578a1199d3df3941a6f04ddbe1f"
    return False


async def filtered_pages(session: Session, writer: Session, service: str, numbered: bool) -> None:
    name = f"{service}-pages-{uuid4().hex}"
    cache, peer = await session.get_cache(name), await writer.get_cache(name)
    lane = f"v{session._protocol_version} {session.format} to {service}"
    number = pof.Int32 if session.format == "pof" else int
    data = {str(i): number(v) for i, v in enumerate((0, 10, 1, 2, 2, 20, 2, 3, 4))}
    expected = {k: v for k, v in data.items() if k != "0"}
    ordered = [number(v) for v in (1, 2, 2, 2, 3, 4, 10, 20)]
    predicate = Filters.greater(Extractors.identity(), number(0))
    order = SafeComparator()
    try:
        await peer.put_all(data)
        keys = [batch async for batch in await cache.key_pages(3, predicate)]
        assert list(map(len, keys)) == [3, 3, 2]
        assert sorted(k for batch in keys for k in batch) == sorted(expected)
        values = [batch async for batch in await cache.value_pages(2, predicate)]
        assert list(map(len, values)) == [2] * 4
        assert sorted(str(v) for batch in values for v in batch) == sorted(map(str, ordered))
        rows = [row async for batch in await cache.entry_pages(3, predicate) for row in batch]
        assert len(rows) == 8
        assert {r.key: r.value for r in rows} == expected
        assert [p async for p in await cache.key_pages(2, Filters.never())] == []
        async with aclosing(await cache.entry_pages(1, predicate)) as stream:
            assert len(await anext(stream)) == 1
        assert await cache.get("0") == number(0)
        print(f"verified filtered batches on {lane}")
        if not numbered:
            return
        assert [v async for batch in await cache.value_pages(3, predicate, order) for v in batch] == ordered
        for comparator in (None, order):
            entries = cache.entry_pager(2, predicate, comparator)
            pages = [await entries.next() for _ in range(5)]
            assert list(map(len, pages)) == [2, 2, 2, 2, 0]
            assert {r.key: r.value for page in pages for r in page} == expected
            if comparator:
                assert [r.value for page in pages for r in page] == ordered
            assert len(await entries.previous()) == 2
            assert len(await entries.page(0)) == 2
        key_pages = cache.key_pager(3, predicate)
        parts = [await key_pages.next() for _ in range(4)]
        assert list(map(len, parts)) == [3, 3, 2, 0]
        assert sorted(k for page in parts for k in page) == sorted(expected)
        pager = cache.value_pager(2, predicate, order)
        for n in (2, 0, 1, 3, 4):
            assert await pager.page(n) == ordered[2 * n : 2 * n + 2]
        await peer.put("added", number(1))
        assert await pager.next() == []
        assert await pager.page(0) == [number(1)] * 2
        assert await cache.entry_pager(4, Filters.never()).next() == []
        print(f"verified numbered pages on {lane}")
    finally:
        await peer.release()
        await cache.destroy()
