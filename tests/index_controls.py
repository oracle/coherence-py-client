# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Verify server index state independently of the add/remove RPC acknowledgments."""

from typing import Any, Sequence

from coherence import Aggregators, NamedMap
from coherence.aggregator import RecordType
from coherence.filter import Filter


def assert_index_plan(
    plan: dict[str, Any], property_name: str | None, ordered: bool | None, kind: RecordType, total: int, matched: int
) -> None:
    """None means absent. False requires an actual unordered index."""
    assert plan["type"]["enum"] == kind.name and plan["results"], plan
    # Earlier CE releases report the extractor's string form instead of its canonical name.
    names = ("IdentityExtractor", "{id}") if property_name is None else (property_name, "." + property_name)
    before = after = 0
    for part in plan["results"]:
        found = False
        for step in part["steps"]:
            records = [record for record in step["indexLookupRecords"] if record["extractor"] in names]
            if not records:
                continue
            found = True
            for record in records:
                index = record.get("index")
                if ordered is None:
                    assert index is None and record["ordered"] is False, record
                else:
                    assert isinstance(index, str) and index.startswith(("Simple:", "Partitioned:")), record
                    assert record["ordered"] is ordered, (ordered, record)

            # Count each lookup once. A subsequent entry scan is a separate step.
            start = step["keySetSizePre"]
            assert 0 <= start <= total, step
            before += start
            if kind is RecordType.TRACE:
                assert 0 <= step["keySetSizePost"] <= start, step
                after += step["keySetSizePost"]
        assert found, (names, part)
    assert before == total, (total, plan)
    if kind is RecordType.TRACE:
        expected = total if ordered is None else matched
        assert after == expected, (expected, plan)


async def verify_index(
    cache: NamedMap[Any, Any],
    observer: NamedMap[Any, Any],
    property_name: str | None,
    predicate: Filter,
    ordered: bool | None,
    keys: Sequence[str],
    *,
    client_predicate: Filter | None = None,
) -> None:
    """Compare the plan and observed index usage with the keys returned to the original client."""
    assert cache.name == observer.name and cache.session.scope == observer.session.scope
    assert observer.session.format == "json"
    total = await cache.size()
    assert 0 < len(keys) < total
    for kind in (RecordType.EXPLAIN, RecordType.TRACE):
        plan = await observer.aggregate(Aggregators.record(kind), filter=predicate)
        assert isinstance(plan, dict), plan
        assert_index_plan(plan, property_name, ordered, kind, total, len(keys))
    # POF numeric operands retain their explicit width on the original client.
    selected = predicate if client_predicate is None else client_predicate
    assert sorted([key async for key in await cache.keys(selected)]) == sorted(keys)
