# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Check that deriving a write leaves all previously built processors alone."""

from typing import Any
from uuid import uuid4

from coherence import Filters, Processors, Session, pof


async def processor_branches(session: Session, peer: Session, service: str) -> None:
    name = f"{service}-branches-{uuid4().hex}"
    cache: Any = await session.get_cache(name)
    observer: Any = await peer.get_cache(name)
    number = pof.Int32 if session.format == "pof" else int
    try:
        base = Processors.nop().and_then(Processors.nop())
        wrapped = base.when(Filters.always())
        left = base.and_then(Processors.conditional_put(Filters.always(), number(99)))
        right = base.and_then(Processors.conditional_put(Filters.always(), number(42)))
        nested = base.and_then(left)

        for processor, steps, stored in (
            (base, [True, True], 7),
            (wrapped, [True, True], 7),
            (left, [True, True, None], 99),
            (right.when(Filters.always()), [True, True, None], 42),
            (nested, [True, True, [True, True, None]], 99),
            (base, [True, True], 7),
        ):
            await observer.put("k", number(7))
            assert await cache.invoke("k", processor) == steps
            assert await observer.get("k") == number(stored)
        print(f"verified processor branches v{session._protocol_version} {session.format} to {service}")
    finally:
        await observer.release()
        await cache.release()
