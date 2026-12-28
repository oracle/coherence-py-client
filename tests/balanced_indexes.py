# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Check ordered indexes against data on both primary owners of an isolated cluster."""

import json
import time
from typing import Any
from uuid import uuid4

from coherence import Extractors, Filters, Session
from coherence.comparator import SafeComparator
from coherence.pof import Int32, Int64
from tests.index_controls import verify_index
from tests.pof_types import NewAccount


def balanced(first: list[Any], second: list[Any]) -> bool:
    """Require matching partition assignments and transfer versions on both services."""
    if len(first) != 3 or len(second) != 3:
        return False
    owners = {first[0], second[0]}
    if len(owners) != 2 or first[1:] != second[1:]:
        return False
    for partitions in first[1:]:
        if len(partitions) != 257 or any({primary, backup} != owners for primary, backup, _ in partitions):
            return False
        if sum(primary == first[0] for primary, _, _ in partitions) not in (128, 129):
            return False
    return True


def ownership(members: tuple[Any, Any]) -> list[Any]:
    return [json.loads(member.request("ownership", "OWNERSHIP")) for member in members]


def wait_for_balance(members: tuple[Any, Any]) -> list[Any]:
    # Start with fresh caches only after the initial partition transfers have settled.
    since = time.monotonic()
    deadline = since + 30
    previous = None
    while True:
        current = ownership(members)
        now = time.monotonic()
        if not balanced(*current):
            previous = None
        elif current != previous:
            previous, since = current, now
        elif now - since >= 1:
            return current
        if now >= deadline:
            raise TimeoutError(f"Index cluster did not settle: {current}")
        time.sleep(0.1)


async def balanced_indexes(session: Session, recorder: Session, service: str, members: tuple[Any, Any]) -> None:
    groups = [member.request(f"keys {service}", "KEYS").split() for member in members]
    assert all(len(group) == 5 for group in groups) and len(set(groups[0] + groups[1])) == 10
    # Arrange three matches and two misses on each member for every predicate.
    amount = 2**32
    accounts = [
        NewAccount("EUR", amount - 1, "Ada"),
        NewAccount("EUR", amount + 1, "Bob"),
        NewAccount("EUR", amount, "Carl"),
        NewAccount("EUR", amount, "Drew"),
        NewAccount("EUR", amount, "Carl"),
    ]
    number = Int32 if session.format == "pof" else int
    target = Int64(amount) if session.format == "pof" else amount

    for field in (None, "balance", "owner"):
        values: list[Any]
        changed: Any
        extractor = Extractors.identity() if field is None else Extractors.extract(field)
        if field is None:
            values = [number(n) for n in (1, 2, 3, 4, 3)]
            changed = number(5)
            predicate = Filters.greater(extractor, 2)
            client_predicate = Filters.greater(extractor, number(2))
        else:
            values = accounts
            changed = NewAccount("EUR", amount, "Zoe")
            if field == "balance":
                predicate = Filters.equals(extractor, amount)
                client_predicate = Filters.equals(extractor, target)
            else:
                predicate = client_predicate = Filters.greater(extractor, "Bob")

        modes: list[tuple[bool, SafeComparator | None]] = [(True, None), (True, SafeComparator())]
        if field == "balance":
            modes.append((False, None))  # Unordered equality lookup still narrows the key set.
        for ordered, comparator in modes:
            name = f"{service}-{uuid4().hex}"
            cache = await session.get_cache(name)
            observer = cache if session is recorder else await recorder.get_map(name)
            expected = [key for group in groups for key in group[2:]]

            async def check(state: bool | None) -> None:
                await verify_index(
                    cache, observer, field, predicate, state, expected, client_predicate=client_predicate
                )

            try:
                await cache.put_all({k: value for group in groups for k, value in zip(group, values, strict=True)})
                # Independently verify local primary keys via Java partition-restricted reads.
                for member, group in zip(members, groups, strict=True):
                    local = member.request(f"local {name}", "LOCAL").split()
                    assert sorted(local) == sorted(group), (group, local)
                assert await cache.size() == 10
                await check(None)
                await cache.add_index(extractor, ordered=ordered, comparator=comparator)
                try:
                    await check(ordered)
                    for group in groups:
                        await cache.put(group[0], changed)
                        expected.append(group[0])
                        await check(ordered)
                finally:
                    await cache.remove_index(extractor)
                await check(None)
            except Exception as error:
                error.add_note(f"{service=} {name=} {field=} {ordered=} {comparator=} {expected=}")
                raise
            finally:
                if observer is not cache:
                    await observer.release()
                await cache.release()
    print(f"verified balanced ordered indexes on v{session._protocol_version} {session.format} to {service}")
