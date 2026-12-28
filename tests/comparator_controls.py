# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Server-side comparator checks on matching and converting S2 services."""

import os
from pathlib import Path
from typing import Any
from uuid import uuid4
from zipfile import ZipFile

from coherence import Comparator, Extractors, Filters, Session
from coherence.comparator import ChainedComparator, ExtractorComparator, InverseComparator, SafeComparator
from coherence.filter import Filter
from coherence.pof import Int32, Int64
from tests.index_controls import recorded_index
from tests.pof_types import NewAccount


def has_sorted_results(deps: str) -> bool:
    # Match JS #241 on the actual proxy JAR, including maintenance backports.
    (proxy,) = [p for p in deps.split(os.pathsep) if Path(p).name.startswith("coherence-grpc-proxy-common-")]
    with ZipFile(proxy) as jar:
        return "com/oracle/coherence/grpc/proxy/common/v0/SortedResultHelper.class" in jar.namelist()


async def comparator_controls(session: Session, recorder: Session, service: str, fixed: bool) -> None:
    cache = await session.get_cache(f"{service}-{uuid4().hex}")
    # The JSON client can decode QueryRecorder plans for the same cache when the index is added via POF.
    observer = cache if session is recorder else await recorder.get_map(cache.name)
    identity = Extractors.identity()
    always = Filters.always()
    number = Int32 if session.format == "pof" else int
    # Before #228 the v1 matching POF service can ignore the requested order.
    check_order = fixed or not (session._protocol_version and session.format == service == "pof")

    async def ordered(predicate: Filter, order: Comparator, data: dict[str, Any], field: str | None = None) -> None:
        rows = [e async for e in await cache.entries(predicate, order)]
        assert len(rows) == len(data) and {e.key: e.value for e in rows} == data
        values = [v async for v in await cache.values(predicate, order)]
        expected = list(data.values())
        for actual in ([e.value for e in rows], values):
            if field:
                # Equal ranks need not have a deterministic order.
                assert len(actual) == len(data) and {v.owner: v for v in actual} == data
                assert [getattr(v, field) for v in actual] == [getattr(v, field) for v in expected]
            elif check_order:
                assert actual == expected, (actual, expected)
            else:
                assert len(actual) == len(data) and set(actual) == set(expected)

    try:
        values = {str(i): number(i) for i in (7, 3, 5, 1)}
        await cache.put_all(values)
        order = SafeComparator()
        async with recorded_index(cache, observer, None, 3, ordered=True, comparator=order):
            await ordered(Filters.greater(identity, number(2)), order, {k: values[k] for k in "357"})
            await ordered(always, InverseComparator(), {k: values[k] for k in "7531"})

        await cache.clear()
        # Force Long in both formats. The comparator receives the extracted balance.
        amount = 2**32
        await cache.put_all({"a": NewAccount("EUR", amount, "Ada"), "b": NewAccount("EUR", amount + 1, "Ben")})
        async with recorded_index(cache, observer, "balance", amount, ordered=True, comparator=order):
            target = Int64(amount) if session.format == "pof" else amount
            assert [key async for key in await cache.keys(Filters.equals("balance", target))] == ["a"]
        print(f"verified ordered indexes on v{session._protocol_version} {session.format} to {service}")

        await cache.clear()
        await cache.put_all({"a": "aa", "b": "ddd", "c": "b", "d": "cc"})
        chain = ChainedComparator([ExtractorComparator("length()"), InverseComparator()])
        await ordered(always, chain, {"c": "b", "d": "cc", "a": "aa", "b": "ddd"})

        if not fixed:
            print(
                f"verified basic comparators on v{session._protocol_version} {session.format} to {service} before #228"
            )
            return
        await cache.clear()
        numbers = {"n": None, "a": number(-9), "b": number(7), "c": number(7), "d": number(300)}
        await cache.put_all(numbers)
        await ordered(always, SafeComparator(), numbers)
        await ordered(always, SafeComparator(null_first=False), {k: numbers[k] for k in "abcdn"})
        await ordered(always, InverseComparator(), {k: numbers[k] for k in "dcban"})

        await cache.clear()
        accounts = {
            name: NewAccount("EUR", n, name)
            for name, n in [("Zoe", 42), ("Ben", 300), ("Ada", 42), ("Cal", -9), ("Max", 999)]
        }
        await cache.put_all(accounts)
        balance = ExtractorComparator(Extractors.extract("balance"))
        selected = Filters.not_equals("owner", "Max")
        ascending = {k: accounts[k] for k in ("Cal", "Zoe", "Ada", "Ben")}
        await ordered(selected, SafeComparator(balance), ascending, "balance")
        await ordered(selected, InverseComparator(balance), dict(reversed(ascending.items())), "balance")
        await ordered(selected, ChainedComparator([balance, InverseComparator("owner")]), ascending)
        print(f"verified sorted queries on v{session._protocol_version} {session.format} to {service} with #228")
    finally:
        if observer is not cache:
            await observer.release()
        await cache.release()
