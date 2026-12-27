# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.


"""Watch scores above ten while a second session changes the backing cache."""

import argparse
import asyncio
from contextlib import AsyncExitStack
from uuid import uuid4

from coherence import CacheOptions, Extractors, Filters, NearCacheOptions, Options, Session
from coherence.event import MapListener
from coherence.pof import Int32


async def run(pof: bool, uncached: bool) -> None:
    number = Int32 if pof else int
    options = Options(ser_format="pof" if pof else "json")
    name = f"pof-scores-{uuid4().hex}"
    async with AsyncExitStack() as cleanup:
        reader = await Session.create(options)
        cleanup.push_async_callback(reader.close)
        writer = await Session.create(options)
        cleanup.push_async_callback(writer.close)

        remote = await writer.get_cache(name)
        cleanup.push_async_callback(remote.remove, "Ada")
        near = None if uncached else NearCacheOptions(mode="invalidate", high_units=100, ttl=30000)
        scores = await reader.get_cache(name, CacheOptions(near_cache_options=near))
        notices: asyncio.Queue[str] = asyncio.Queue()
        listener: MapListener[str, object] = MapListener().on_any(lambda event: notices.put_nowait(event.description))
        await scores.add_map_listener(listener)
        cleanup.push_async_callback(scores.remove_map_listener, listener)
        qualified = Filters.greater(Extractors.identity(), number(10))

        async with await scores.view(qualified, max_entries=100, max_bytes=65536) as view:
            for score in (12, 17, 9):
                await remote.put("Ada", number(score))
                # A notification and a completed view repair are separate milestones.
                async with asyncio.timeout(10):
                    change = await notices.get()
                    expected = {e.key: e.value async for e in await remote.entries(filter=qualified)}
                    while True:
                        await view.wait_ready()
                        actual = {e.key: e.value for e in await view.snapshot()}
                        if expected == actual:
                            break
                        await asyncio.sleep(0.01)
                print(change, "qualified", actual)
                print("First read", await scores.get("Ada"), "repeat", await scores.get("Ada"))
            stats = scores.near_cache_stats
            if stats is not None:
                print("Near hits", stats.hits, "misses", stats.misses)
            print("View metrics", view.metrics)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pof", action="store_true", help="Use experimental typed POF scores")
    parser.add_argument("--uncached", action="store_true", help="Read keys directly from the server")
    args = parser.parse_args()
    asyncio.run(run(args.pof, args.uncached))
