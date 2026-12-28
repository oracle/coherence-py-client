# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Verify server index state independently of the add/remove RPC acknowledgments."""

from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

from coherence import Aggregators, Comparator, Extractors, Filters, NamedMap


def assert_index_plan(plan: dict[str, Any], property_name: str | None, ordered: bool | None) -> None:
    """None means absent. False requires an actual unordered index."""
    assert plan["type"]["enum"] == "EXPLAIN", plan
    assert plan["results"], plan
    # Earlier CE releases report the extractor's string form instead of its canonical name.
    names = ("IdentityExtractor", "{id}") if property_name is None else (property_name, "." + property_name)
    for part in plan["results"]:
        matches = [
            record for step in part["steps"] for record in step["indexLookupRecords"] if record["extractor"] in names
        ]
        assert matches, (names, part)
        for record in matches:
            index = record.get("index")
            if ordered is None:
                assert index is None and record["ordered"] is False, record
            else:
                assert isinstance(index, str) and index.startswith(("Simple:", "Partitioned:")), record
                assert record["ordered"] is ordered, (ordered, record)


@asynccontextmanager
async def recorded_index(
    cache: NamedMap[Any, Any],
    observer: NamedMap[Any, Any],
    property_name: str | None,
    match: int,
    *,
    ordered: bool,
    comparator: Comparator | None = None,
) -> AsyncIterator[None]:
    """Check the same equality lookup before adding, while present and after removal."""
    assert cache.name == observer.name and cache.session.scope == observer.session.scope
    assert observer.session.format == "json"
    extractor = Extractors.identity() if property_name is None else Extractors.extract(property_name)
    predicate = Filters.equals(extractor, match)

    async def check(expected: bool | None) -> None:
        plan = await observer.aggregate(Aggregators.record(), filter=predicate)
        assert isinstance(plan, dict), plan
        assert_index_plan(plan, property_name, expected)

    await check(None)
    await cache.add_index(extractor, ordered=ordered, comparator=comparator)
    try:
        await check(ordered)
        yield
    finally:
        await cache.remove_index(extractor)
    await check(None)
