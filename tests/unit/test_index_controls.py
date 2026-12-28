# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

from typing import Any

import pytest

from tests.index_controls import assert_index_plan


def plan(*partials: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "type": {"enum": "EXPLAIN"},
        "results": [{"steps": [{"indexLookupRecords": records}]} for records in partials],
    }


def test_ordered_index_requires_every_partial_to_confirm_the_extractor() -> None:
    ordered = {"extractor": "age", "index": "Partitioned: Size=7", "ordered": True}
    unrelated = dict(ordered, extractor="name")
    unordered = dict(ordered, ordered=False)
    missing = {"extractor": "age", "ordered": False}

    assert_index_plan(plan([unrelated, ordered], [dict(ordered, extractor=".age")]), "age", True)
    assert_index_plan(plan([unordered]), "age", False)
    assert_index_plan(plan([unrelated, missing]), "age", None)

    for partial in ([], [unrelated], [unordered], [missing], [dict(ordered, index="")], [ordered, unordered]):
        with pytest.raises(AssertionError):
            assert_index_plan(plan([ordered], partial), "age", True)
    for report in (plan(), plan([]), plan([unrelated]), plan([missing], [unordered])):
        with pytest.raises(AssertionError):
            assert_index_plan(report, "age", None)
