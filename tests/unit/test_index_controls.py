# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

from typing import Any
from unittest.mock import Mock, patch

import pytest

from coherence.aggregator import RecordType
from tests.balanced_indexes import balanced, wait_for_balance
from tests.index_controls import assert_index_plan
from tests.index_transfer import ROWS, Case, residual_keys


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


def test_balanced_ownership_requires_agreement_on_both_services() -> None:
    pof = [[1, 2, 3]] * 128 + [[2, 1, 5]] * 129
    java = list(reversed(pof))
    assert balanced([1, pof, java], [2, pof, java])
    assert not balanced([1, pof, java], [1, pof, java])
    assert not balanced([1, pof, java], [2, pof, java[1:] + [java[0]]])
    assert not balanced([1, pof, java], [2, [[1, 2, 4], *pof[1:]], java])

    for invalid in ([], pof[:-1], [[1, 2, 3]] * 257, [[1, 1, 3], *pof[1:]], [[1, 3, 3], *pof[1:]]):
        assert not balanced([1, pof, invalid], [2, pof, invalid])


def test_balance_wait_restarts_when_ownership_changes() -> None:
    partitions = [[1, 2, 3]] * 128 + [[2, 1, 5]] * 129
    changed = [[1, 2, 4], *partitions[1:]]
    first = [[1, partitions, partitions], [2, partitions, partitions]]
    second = [[1, partitions, changed], [2, partitions, changed]]
    with patch("tests.balanced_indexes.time") as clock, patch("tests.balanced_indexes.ownership") as read:
        clock.monotonic.side_effect = [0, 0, 0.8, 1.1, 2]
        read.side_effect = [first, second, second, second]
        assert wait_for_balance((None, None)) == second
        assert read.call_count == 4


def test_transfer_trace_requires_exact_lookup_and_scan_counts() -> None:
    ordered = {"extractor": "balance", "index": "Partitioned: Size=4", "ordered": True}
    trace = plan([ordered], [ordered])
    trace["type"]["enum"] = "TRACE"
    original, incoming = trace["results"]
    original["steps"][0]["keySetSizePost"] = 2
    incoming["steps"][0]["keySetSizePost"] = 1
    scan = {"indexLookupRecords": [], "keySetSizePre": 2, "keySetSizePost": 1}
    original["steps"].append(scan)

    # The incoming owner reduces two rows to one. The original scans both and keeps one.
    assert_index_plan(trace, "balance", True, RecordType.TRACE, 4, 2, residual=(2, 1))
    for wrong in [(0, 0), (1, 0), (2, 0), (3, 2)]:
        with pytest.raises(AssertionError):
            assert_index_plan(trace, "balance", True, RecordType.TRACE, 4, 2, residual=wrong)

    for invalid in [dict(scan, keySetSizePre=1), dict(scan, indexLookupRecords=[ordered])]:
        original["steps"][1] = invalid
        with pytest.raises(AssertionError):
            assert_index_plan(trace, "balance", True, RecordType.TRACE, 4, 2, residual=(2, 1))


def test_transfer_residual_scan_is_specific_to_owner_and_history() -> None:
    first, second = Mock(), Mock()
    first.request.return_value = "k00"
    second.request.return_value = " ".join(sorted(ROWS.keys() - {"k00"}))
    cache = Mock()
    cache.name = "pof-test"
    case = Case("pof", "read", cache, Mock())
    with patch("tests.index_transfer.index_state", side_effect=lambda member, name: member.state):
        first.state, second.state = "partial", "complete"
        for history in ("read", "removed"):
            case.history = history
            assert residual_keys((first, second), case, False) == {"k00"}
            with pytest.raises(AssertionError):
                residual_keys((first, second), case, True)
        for history in ("retained", "writes"):
            case.history = history
            with pytest.raises(AssertionError):
                residual_keys((first, second), case, False)

        case.history = "read"
        first.state, second.state = "complete", "partial"
        with pytest.raises(AssertionError):
            residual_keys((first, second), case, False)
        second.state = "complete"
        assert not residual_keys((first, second), case, True)
        second.request.return_value = "k00"
        with pytest.raises(AssertionError):
            residual_keys((first, second), case, True)
