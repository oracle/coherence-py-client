# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

from typing import Any

import pytest

from coherence import Extractors as X
from coherence import Filters as F
from coherence import pof
from coherence._local_query import local_filter, local_order
from coherence.filter import NotFilter
from tests.unit import test_view_changes
from tests.unit.test_view import Source

source = test_view_changes.source


@pytest.mark.asyncio
async def test_committed_lookup(source: Source) -> None:
    codec = source.events.serializer
    a, b = (pof.Int32(1), pof.Int64(1)) if codec.format == "pof" else (True, 1)
    opening = source.open()
    await source.subscribe()
    source.row(a, ["copy"])
    source.row(b, None)
    source.rows.finish()
    view = await opening
    try:
        rows = await view.get_all(iter([b, "no", a, b]))
        assert [type(r.key) for r in rows] == [type(b), type(a)]
        assert rows[0].value is None
        rows[1].value.clear()
        assert await view.get(a) == ["copy"]
        assert await view.get_all(()) == ()
        assert await view.lookup("absent") is None
        hit = await view.lookup(b)
        assert hit is not None and hit.value is None
    finally:
        await source.close_view(view)


@pytest.mark.asyncio
async def test_index_intersection_and_selection(source: Source) -> None:
    opening = source.open()
    await source.subscribe()
    for key, value in [("d", None), ("c", "\ue000"), ("b", "\U00010000"), ("a", "\U00010000")]:
        source.row(key, value)
    source.rows.finish()
    view = await opening
    try:
        ids = X.identity()
        assert [r.key for r in await view.select_local(order_by=ids)] == ["d", "a", "b", "c"]
        assert [r.key for r in await view.select_local(order_by=ids, reverse=True)] == ["c", "a", "b", "d"]
        chosen = F.between(X.key(), "a", "d", False, True).And(F.is_not_none(ids))
        assert [r.key for r in await view.select_local(chosen, order_by=X.key())] == ["b", "c"]
        assert [r.key for r in await view.select_local(F.is_none(ids))] == ["d"]
        assert await view.select_local(F.any([])) == ()
        assert len(await view.select_local(F.all([]))) == 4
        async with await view.index(java_strings=True) as index, await view.index() as standard:
            assert await index.range_keys() == ("a", "b", "c")
            assert await standard.range_keys() == ("c", "a", "b")
            assert [r.key for r in await view.select_indexed(index.between(), standard.between("\U00010000"))] == [
                "a",
                "b",
            ]
            assert [r.key for r in await view.select_indexed(index.between("\U00010000", include_lower=False))] == ["c"]
            bound = index.between()
        with pytest.raises(RuntimeError):
            await view.select_indexed(bound)
    finally:
        await source.close_view(view)


def test_direct_fields_and_bounded_operands() -> None:
    members = {1, 2}
    check = local_filter(F.is_in("n", members).And(NotFilter(F.equals(X.key("id"), "bad"))))
    members.clear()
    assert check({"id": "ok"}, {"n": 2})
    assert not check({"id": "bad"}, {"n": 1})
    assert not check({"id": "ok"}, None)
    assert local_filter(F.not_equals("n", 1))("k", None)
    assert local_filter(F.is_none("n"))("k", None)
    assert not local_filter(F.is_in("n", set()))("k", {"n": 1})
    with pytest.raises(ValueError, match="Missing"):
        check({"id": "ok"}, {})
    with pytest.raises(TypeError):
        check({"id": "ok"}, {"n": True})
    with pytest.raises(TypeError):
        local_filter(F.equals("n", pof.Int64(1)))("k", {"n": pof.Int32(1)})
    for property_name in ("x.y()", "length()", "_private"):
        with pytest.raises(ValueError):
            local_filter(F.never().And(F.equals(property_name, "bad")))
    cycle: Any = F.all([])
    cycle.filters.append(cycle)
    with pytest.raises(ValueError, match="nesting"):
        local_filter(cycle)
    with pytest.raises(ValueError, match="size"):
        local_filter(F.all([F.always()] * 65536))
    order = local_order(X.key())
    order("s", None)
    with pytest.raises(TypeError):
        order(1, None)
