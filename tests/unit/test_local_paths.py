# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Bounded direct-field traversal never invokes application properties or methods."""

import asyncio
from copy import deepcopy
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from coherence import Extractors as X
from coherence import Filters as F
from coherence import pof
from coherence._local_query import local_filter, local_order
from coherence.event import MapLifecycleEvent
from coherence.extractor import ChainedExtractor, UniversalExtractor
from tests.unit import test_view_changes
from tests.unit.test_view import Source

source = test_view_changes.source


def test_boolean_comparisons_and_nulls() -> None:
    check = local_filter(F.is_in("child.enabled", [True]))
    assert check(None, {"child": {"enabled": True}})
    assert not check(None, {"child": {"enabled": False}})
    assert not check(None, {"child": None})
    assert local_filter(F.is_none("child.enabled"))(None, None)
    assert local_filter(F.between("child.enabled", False, True))(None, {"child": {"enabled": False}})
    with pytest.raises(TypeError, match="matching scalar"):
        local_filter(F.equals("child.enabled", True))(None, {"child": {"enabled": 1}})
    with pytest.raises(TypeError, match="Mixed"):
        local_filter(F.is_in("child.enabled", [True, 1]))
    rank = local_order(X.extract("child.enabled"))
    assert rank(None, {"child": {"enabled": False}}) < rank(None, {"child": {"enabled": True}})
    with pytest.raises(TypeError, match="Mixed"):
        rank(None, {"child": {"enabled": 0}})


def test_nested_key_fields_and_frozen_path() -> None:
    path = X.extract("child.rank")
    check = local_filter(F.equals(X.key(path), pof.Int64(7)))
    path.extractors.clear()
    assert check(SimpleNamespace(child=SimpleNamespace(rank=pof.Int64(7))), None)
    with pytest.raises(TypeError):
        check({"child": {"rank": pof.Int32(7)}}, None)
    with pytest.raises(ValueError, match="Missing"):
        check({"child": {}}, None)


def test_getters_methods_and_containers_are_not_traversed() -> None:
    class Object:
        @property
        def child(self) -> Any:
            raise AssertionError("getter must not run")

    check = local_filter(F.equals("child.rank", 1))
    with pytest.raises(ValueError, match="Missing"):
        check(None, Object())
    for bad in ([{"rank": 1}], (1,), "rank", 1):
        with pytest.raises(TypeError, match="stored fields"):
            check(None, {"child": bad})
    for path in ("child.rank()", "child._private", "child.0", "child.rank[0]"):
        with pytest.raises(ValueError):
            local_filter(F.never().And(F.equals(path, 1)))
    with pytest.raises(ValueError):
        local_order(UniversalExtractor("child", []))


def test_path_and_predicate_budgets() -> None:
    path = ChainedExtractor([UniversalExtractor("x")] * 64)
    check = local_filter(F.equals(path, 1))
    value: Any = 1
    for _ in range(64):
        value = {"x": value}
    assert check(None, value)
    with pytest.raises(ValueError, match="path"):
        local_order(ChainedExtractor([UniversalExtractor("x")] * 65))
    with pytest.raises(ValueError, match="size"):
        local_filter(F.all([F.equals(path, 1)] * 1100))
    path.extractors.append(path)
    with pytest.raises(ValueError):
        local_filter(F.equals(path, 1))


@pytest.mark.asyncio
async def test_detached_nested_selection_and_java_string_ties(source: Source) -> None:
    task = source.open()
    await source.subscribe()
    for key, value in [
        ("d", None),
        ("c", {"child": {"name": "\ue000", "active": False}}),
        ("b", {"child": {"name": "\U00010000", "active": True}}),
        ("a", {"child": {"name": "\U00010000", "active": True}}),
    ]:
        source.row(key, value)
    source.rows.finish()
    view = await task
    try:
        rows = await view.select_local(F.equals("child.active", True), order_by=X.extract("child.name"), reverse=True)
        assert [r.key for r in rows] == ["a", "b"]
        rows[0].value["child"]["active"] = False
        assert (await view.get("a"))["child"]["active"] is True
        assert [r.key for r in await view.select_local(order_by=X.extract("child.name"))] == ["d", "a", "b", "c"]
        assert [r.key for r in await view.select_local(order_by=X.extract("child.active"), reverse=True)] == [
            "a",
            "b",
            "c",
            "d",
        ]
    finally:
        await source.close_view(view)


@pytest.mark.asyncio
async def test_nested_selection_discards_a_withdrawn_generation(source: Source) -> None:
    view = await test_view_changes.ready(source, {"child": {"active": True}})

    def withdraw(value: Any) -> Any:
        source.manager._emitter.emit(MapLifecycleEvent.TRUNCATED.value, "events")
        return deepcopy(value)

    with patch("coherence.view.deepcopy", side_effect=withdraw):
        with pytest.raises(ConnectionError, match="retired|recovering"):
            await view.select_local(F.equals("child.active", True))
    await source.query()
    source.rows.finish()
    await asyncio.wait_for(view.wait_ready(), 2)
    await source.close_view(view)
