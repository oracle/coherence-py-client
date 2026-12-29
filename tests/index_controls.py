# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Verify server index state independently of the add/remove RPC acknowledgments."""

from typing import Any, Sequence

from coherence import Aggregators, NamedMap
from coherence.aggregator import QueryRecord, QueryStep, RecordType
from coherence.filter import Filter


def assert_index_plan(
    plan: dict[str, Any],
    property_name: str | None,
    ordered: bool | None,
    kind: RecordType,
    total: int,
    matched: int,
    *,
    residual: tuple[int, int] = (0, 0),
) -> None:
    """None means absent. False requires an actual unordered index."""
    assert plan["type"]["enum"] == kind.name and plan["results"], plan
    # Earlier CE releases report the extractor's string form instead of its canonical name.
    names = ("IdentityExtractor", "{id}") if property_name is None else (property_name, "." + property_name)
    before = after = scanned = scan_matches = 0
    for part in plan["results"]:
        # These probes use a single predicate. Each partial has one lookup
        # and TRACE may follow it with a scan of the retained candidates.
        steps = part["steps"]
        assert len(steps) == 1 or (kind is RecordType.TRACE and len(steps) == 2), part
        lookup = steps[0]
        records = [record for record in lookup["indexLookupRecords"] if record["extractor"] in names]
        assert records, (names, part)
        for record in records:
            index = record.get("index")
            if ordered is None:
                assert index is None and record["ordered"] is False, record
            else:
                assert isinstance(index, str) and index.startswith(("Simple:", "Partitioned:")), record
                assert record["ordered"] is ordered, (ordered, record)

        start = lookup["keySetSizePre"]
        assert 0 <= start <= total, lookup
        before += start
        # EXPLAIN reports an estimate. Only TRACE measures the reduction.
        if kind is RecordType.TRACE:
            retained = lookup["keySetSizePost"]
            assert 0 <= retained <= start, lookup
            after += retained
            if len(steps) == 2:
                scan = steps[1]
                assert not scan["indexLookupRecords"] and scan["keySetSizePre"] == retained, scan
                assert 0 <= scan["keySetSizePost"] <= retained, scan
                scanned += retained
                scan_matches += scan["keySetSizePost"]
    assert before == total, (total, plan)
    if kind is RecordType.TRACE:
        expected_scan = (total, matched) if ordered is None else residual
        assert (scanned, scan_matches) == expected_scan, (expected_scan, plan)
        assert after - scanned + scan_matches == matched, (matched, plan)


def _step_shape(step: QueryStep) -> dict[str, Any]:
    return {
        "filter": step.filter,
        "efficiency": step.efficiency,
        "keySetSizePre": step.key_set_size_pre,
        "keySetSizePost": step.key_set_size_post,
        "indexLookupRecords": [
            {"extractor": item.extractor, "ordered": item.ordered, "index": item.index}
            for item in step.index_lookup_records
        ],
        "subSteps": [_step_shape(child) for child in step.sub_steps],
    }


def _signature(step: dict[str, Any]) -> tuple[Any, ...]:
    # Duration and index footprint can change between the two independent requests.
    indexes = sorted(
        (r["extractor"], r["ordered"], (r.get("index") or "").partition(":")[0]) for r in step["indexLookupRecords"]
    )
    return (
        step["filter"],
        step["efficiency"],
        step["keySetSizePre"],
        step["keySetSizePost"],
        indexes,
        [_signature(s) for s in step["subSteps"]],
    )


def compare_plans(native: QueryRecord, observer: dict[str, Any]) -> dict[str, Any]:
    """Match every partial by its partition mask, independent of member arrival order."""
    assert native.type.name == observer["type"]["enum"]
    expected = {}
    for part in observer["results"]:
        mask = part["partitionSet"]
        assert mask["partitionCount"] == 257
        partitions = frozenset(i for i in range(257) if mask["bits"][i // 64] & (1 << (i % 64)))
        assert partitions and partitions not in expected
        expected[partitions] = [_signature(s) for s in part["steps"]]
    covered: set[int] = set()
    rows = []
    for result in native.results:
        assert result.partition_count == 257 and covered.isdisjoint(result.partitions)
        covered.update(result.partitions)
        steps = [_step_shape(s) for s in result.steps]
        assert result.partitions in expected, (native, observer)
        assert expected.pop(result.partitions) == [_signature(s) for s in steps], (native, observer)
        rows.append({"steps": steps})
    assert not expected and covered == set(range(257))
    return {"type": {"enum": native.type.name}, "results": rows}


async def verify_index(
    cache: NamedMap[Any, Any],
    observer: NamedMap[Any, Any],
    property_name: str | None,
    predicate: Filter,
    ordered: bool | None,
    keys: Sequence[str],
    *,
    client_predicate: Filter | None = None,
    residual_keys: frozenset[str] = frozenset(),
) -> None:
    """Compare the plan and observed index usage with the keys returned to the original client."""
    assert cache.name == observer.name and cache.session.scope == observer.session.scope
    assert observer.session.format == "json"
    total = await cache.size()
    assert 0 < len(keys) < total
    residual = (len(residual_keys), len(residual_keys.intersection(keys)))
    selected = predicate if client_predicate is None else client_predicate
    for kind in (RecordType.EXPLAIN, RecordType.TRACE):
        plan = await observer.aggregate(Aggregators.record(kind), filter=predicate)
        assert isinstance(plan, dict), plan
        assert_index_plan(plan, property_name, ordered, kind, total, len(keys), residual=residual)
        if cache.session.format == "pof":
            native = await cache.aggregate(Aggregators.record(kind), filter=selected)
            assert isinstance(native, QueryRecord)
            projected = compare_plans(native, plan)
            assert_index_plan(projected, property_name, ordered, kind, total, len(keys), residual=residual)
    # A diagnostic is independent of the actual query and its result keys.
    assert sorted([key async for key in await cache.keys(selected)]) == sorted(keys)
    if cache.session.format == "pof":
        print(f"verified native plans on v{cache.session._protocol_version} to {cache.name.split('-')[0]} {ordered=}")
