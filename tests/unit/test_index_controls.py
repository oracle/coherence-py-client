# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

from typing import Any

import pytest

from coherence.aggregator import RecordType
from tests.index_controls import assert_index_plan


def plan(*partials: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "type": {"enum": "EXPLAIN"},
        "results": [{"steps": [{"indexLookupRecords": records, "keySetSizePre": 2}]} for records in partials],
    }


def test_ordered_index_requires_every_partial_to_confirm_the_extractor() -> None:
    ordered = {"extractor": "age", "index": "Partitioned: Size=7", "ordered": True}
    unrelated = dict(ordered, extractor="name")
    unordered = dict(ordered, ordered=False)
    missing = {"extractor": "age", "ordered": False}

    assert_index_plan(
        plan([unrelated, ordered], [dict(ordered, extractor=".age")]), "age", True, RecordType.EXPLAIN, 4, 2
    )
    assert_index_plan(plan([unordered]), "age", False, RecordType.EXPLAIN, 2, 1)
    assert_index_plan(plan([unrelated, missing]), "age", None, RecordType.EXPLAIN, 2, 1)

    for partial in ([], [unrelated], [unordered], [missing], [dict(ordered, index="")], [ordered, unordered]):
        with pytest.raises(AssertionError):
            assert_index_plan(plan([ordered], partial), "age", True, RecordType.EXPLAIN, 4, 2)
    for report in (plan(), plan([]), plan([unrelated]), plan([unordered])):
        with pytest.raises(AssertionError):
            assert_index_plan(report, "age", None, RecordType.EXPLAIN, 2, 1)


def test_trace_counts_lookup_steps_once_and_excludes_the_residual_scan() -> None:
    ordered = {"extractor": "age", "index": "Simple: Size=2", "ordered": True}
    trace = plan([ordered, ordered], [ordered])
    trace["type"]["enum"] = "TRACE"
    for part in trace["results"]:
        part["steps"][0]["keySetSizePost"] = 1
    assert_index_plan(trace, "age", True, RecordType.TRACE, 4, 2)
    with pytest.raises(AssertionError):
        assert_index_plan(trace, "age", True, RecordType.TRACE, 4, 3)

    scan = plan([{"extractor": "age", "ordered": False}])
    scan["type"]["enum"] = "TRACE"
    steps = scan["results"][0]["steps"]
    steps[0]["keySetSizePost"] = 2
    steps.append({"indexLookupRecords": [], "keySetSizePre": 2, "keySetSizePost": 1})
    assert_index_plan(scan, "age", None, RecordType.TRACE, 2, 1)
    steps[0]["keySetSizePost"] = 1
    with pytest.raises(AssertionError):
        assert_index_plan(scan, "age", None, RecordType.TRACE, 2, 1)
