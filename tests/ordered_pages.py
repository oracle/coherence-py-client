# Copyright (c) 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Real CacheService 3 pages and old-proxy refusal with independent readback."""

import os
from pathlib import Path
from typing import Any
from uuid import uuid4
from zipfile import ZipFile

from coherence import Extractors, Filters, OperationNotSupportedError, Session
from coherence.comparator import ExtractorComparator


def has_ordered_pages(deps: str) -> bool:
    # Select expected outcomes in the split-member suite only. The client
    # negotiates its own stream and leaves the owner checks to the service.
    registry = "com/oracle/coherence/grpc/proxy/common/cache/QueryPageRegistry.class"
    for jar in deps.split(os.pathsep):
        if Path(jar).name.startswith("coherence-grpc-proxy-"):
            with ZipFile(jar) as archive:
                if registry in archive.namelist():
                    return True
    return False


async def ordered_pages(session: Session, writer: Session, service: str, supported: bool) -> None:
    name = f"{service}-ordered-pages-{uuid4().hex}"
    cache = await session.get_cache(name)
    peer = await writer.get_cache(name)
    lane = f"v{session._protocol_version} {session.format} to {service}"
    data = {"z": "last", "b": "first", "a": "first", "n": None, "c": "omit"}
    try:
        for key, value in data.items():
            await peer.put(key, value)
        if not session._protocol_version or not supported:
            try:
                await anext(cache.ordered_pages(1, target="key"))
            except OperationNotSupportedError:
                pass
            else:
                raise AssertionError("Expected unsupported ordered pages")
            assert await cache.get("a") == "first"
            print(f"verified ordered pages unsupported on {lane}")
            return

        async def check(expected: str, **options: Any) -> None:
            predicate = Filters.not_equals(Extractors.identity(), "omit")
            async with cache.ordered_pages(2, filter=predicate, **options) as pages:
                predicate.value = "first"
                results = [page async for page in pages]
            assert [len(page) for page in results] == [2, 2]
            assert [(e.key, e.value) for page in results for e in page] == [(k, data[k]) for k in expected]

        await check("abnz", target="key")
        await check("znba", target="key", descending=True)
        for options in (
            dict(target="value"),
            dict(target="entry", comparator=ExtractorComparator(Extractors.identity())),
        ):
            await check("nabz", **options)
            await check("zabn", descending=True, **options)
        assert not [p async for p in cache.ordered_pages(1, target="key", filter=Filters.never())]
        async with cache.ordered_pages(1, target="key") as pages:
            assert (await anext(pages))[0].key == "a"
            await peer.remove("a")
            assert (await anext(pages))[0].key == "b"
        assert await cache.contains_key("n") and await cache.get("n") is None
        assert await peer.get("b") == "first"
        pages = cache.ordered_pages(1, target="key")
        assert (await anext(pages))[0].key == "b"
        await cache.truncate()
        try:
            await anext(pages)
        except ConnectionError:
            pass
        else:
            raise AssertionError("Expected the truncate acknowledgement to invalidate the query")
        assert await cache.size() == 0 and await peer.size() == 0
        print(f"verified ordered pages and truncate on {lane}")
    finally:
        await peer.release()
        await cache.release()
