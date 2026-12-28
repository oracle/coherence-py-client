# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Compare each live view with a fresh filtered query from a second session."""

import asyncio
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

from coherence import Extractors, Filters, Session, pof
from coherence.filter import Filter
from tests.pof_types import Key, NewAccount


@dataclass(frozen=True)
class Case:
    predicate: Filter
    match: Any
    changed: Any
    remains: bool = False
    key: Any = "k"
    excluded_key: Any = None


def _cases(wire: str, service: str) -> list[Case]:
    identity = Extractors.identity()
    cases = [
        Case(Filters.like(identity, "a!_%", "!", True), "A_0", "Abc"),
        Case(Filters.like(identity, "0%"), "0x", "%"),
        Case(Filters.like(identity, "0%", "0"), "%", "0x"),
        Case(Filters.regex(identity, "A.*"), "Abc", "abc"),
        Case(Filters.present(), None, "changed", remains=True),
        Case(Filters.equals(Extractors.key(), "k"), "first", "second", remains=True, excluded_key="other"),
    ]
    # Exercise an extracted collection in a JSON object and a typed collection in POF.
    tags = Extractors.extract("tags") if wire == "json" else identity

    def values(*items: str) -> Any:
        return {"tags": list(items)} if wire == "json" else list(items)

    cases.extend(
        [
            Case(Filters.contains(tags, "b"), values("a", "b"), values("a")),
            Case(Filters.contains_all(tags, {"a", "b"}), values("a", "b"), values("b")),
            Case(Filters.contains_any(tags, {"a", "b"}), values("b"), values("c")),
        ]
    )
    if wire == "json":
        cases.extend(
            [
                Case(Filters.like("label", "A%"), {"label": "Ada"}, {"label": None}),
                Case(Filters.like("label", "A%"), {"label": "Ada"}, {"other": "Ada"}),
            ]
        )
    if wire == "pof" and service == "pof":
        key = Key(2**53 + 1, "west")
        other = Key(2**53, "east")
        cases.extend(
            [
                Case(Filters.equals(Extractors.key("tenant"), "west"), "first", "second", True, key, other),
                Case(
                    Filters.equals(Extractors.pof(1, pof.Int64).from_key(), pof.Int64(key.id)),
                    "first",
                    "second",
                    True,
                    key,
                    other,
                ),
                Case(
                    Filters.equals(Extractors.pof(0, str), "Ada"),
                    NewAccount("EUR", 42, "Ada"),
                    NewAccount("EUR", 42, None),
                ),
            ]
        )
    return cases


async def _lifecycle(session: Session, writer: Session, service: str, case: Case) -> None:
    name = f"{service}-{uuid4().hex}"
    reader = await session.get_cache(name)
    peer = await writer.get_cache(name)
    key = case.key
    try:
        if case.excluded_key is not None:
            await peer.put(case.excluded_key, case.match)
        await peer.put(key, case.match)
        async with await reader.view(case.predicate) as view:

            async def check(expected: dict[Any, Any]) -> None:
                async with asyncio.timeout(6):
                    while view.metrics.pending_keys or {e.key: e.value for e in await view.snapshot()} != expected:
                        await asyncio.sleep(0.01)
                assert {e.key: e.value async for e in await peer.entries(filter=case.predicate)} == expected

            await check({key: case.match})
            await peer.put(key, case.changed)
            await check({key: case.changed} if case.remains else {})
            await peer.put(key, case.match)
            await check({key: case.match})
            await peer.remove(key)
            await check({})
            await peer.put(key, case.match, ttl=1000)
            await check({key: case.match})
            await check({})
            assert not await peer.contains_key(key)
            assert view.metrics.resync_count == 0

            # The missed insert requires a fresh scan. The following delete requires a live subscription.
            manager = reader._events_manager
            manager._disconnect()
            assert not view.ready
            await peer.put(key, case.match)
            await manager._reconnect()
            await asyncio.wait_for(view.wait_ready(), 6)
            await check({key: case.match})
            await peer.remove(key)
            await check({})
            assert view.metrics.resync_count == 1
    except Exception as error:
        error.add_note(f"v{session._protocol_version} {session.format} to {service}: {case!r}")
        raise
    finally:
        await reader.release()
        await peer.release()


async def view_predicates(session: Session, writer: Session, service: str) -> None:
    cases = _cases(session.format, service)
    async with asyncio.TaskGroup() as group:
        for case in cases:
            group.create_task(_lifecycle(session, writer, service, case))
    print(f"verified {len(cases)} view predicates on v{session._protocol_version} {session.format} to {service}")
