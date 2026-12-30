# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Shared definitions on a real proxy and an independent storage member."""

from uuid import uuid4

from coherence import Aggregators as A
from coherence import Extractors, Filters, Session, pof
from coherence._messaging import RemoteError
from coherence.client import OperationNotSupportedError


async def continuous(session: Session, peer: Session, service: str, core: str) -> None:
    name = f"{service}-{uuid4().hex}"
    cache = await session.get_cache(name)
    other = await peer.get_map(name)
    number = pof.Int32 if session.format == "pof" else int
    version = session._protocol_version
    identity = Extractors.identity()
    predicate = Filters.greater(identity, number(10))
    try:
        await cache.put_all({"a": number(12), "b": number(5)})
        if not version or core.startswith(("coherence-14.", "coherence-15.")):
            try:
                await cache.continuous_aggregation(A.count(), predicate).register()
            except OperationNotSupportedError:
                pass
            else:
                raise AssertionError("Expected an unsupported proxy")
            assert await cache.get("a") == number(12)
            assert await cache.aggregate(A.count()) == number(2)
            print(f"verified continuous unsupported on v{version} {session.format} to {service}")
            return

        count = cache.continuous_aggregation(A.count(), predicate)
        maximum = cache.continuous_aggregation(A.max(identity), predicate)
        predicate.value = number(1000)
        match = Filters.greater(identity, number(10))
        shared = other.continuous_aggregation(A.count(), match)

        async def compare(n: int, high: int | None) -> None:
            assert await shared.query() == number(n)
            assert await cache.aggregate(A.count(), filter=match) == number(n)
            assert await maximum.query() == (None if high is None else number(high))

        await count.register()
        await maximum.register()
        await compare(1, 12)
        await other.put("b", number(19))
        await compare(2, 19)
        await other.put("b", number(1))
        await compare(1, 12)
        await other.remove("a")
        await compare(0, None)
        await other.put("a", number(14))
        await compare(1, 14)
        await count.remove()
        try:
            await shared.query()
        except RemoteError:
            pass
        else:
            raise AssertionError("Removed definition still available")
        assert await maximum.query() == number(14)
        await maximum.remove()
        await other.put("b", number(11))
        for builder in (A.min, A.sum, A.average, A.distinct):
            agent = builder(identity)
            definition = cache.continuous_aggregation(agent)
            await definition.register()
            result = await other.continuous_aggregation(agent).query()
            expected = await other.aggregate(agent)
            if isinstance(expected, list):
                assert len(result) == len(expected)
                assert set(result) == set(expected)
            else:
                assert result == expected
            await definition.remove()
        await shared.register()
        await other.release()
        try:
            await shared.query()
        except RuntimeError as error:
            assert "released" in str(error)
        else:
            raise AssertionError("Released cache still usable")
        assert await count.query() == number(2)
        await count.remove()
        assert await cache.size() == 2
        print(f"verified continuous aggregation on v{version} {session.format} to {service}")
    finally:
        await other.release()
        await cache.destroy()
