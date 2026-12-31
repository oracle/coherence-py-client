# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.
"""Complete-query publication, exact ties and callback isolation."""

import asyncio
from typing import Any
from unittest.mock import MagicMock

import pytest

from coherence import Extractors, request_timeout
from coherence.client import NamedMap
from tests.unit.test_reconcile import Transport
from tests.unit.test_reconcile import transport as transport_fixture

transport = transport_fixture


async def submit(w: Transport, method: str, *args: Any, **options: Any) -> asyncio.Task[Any]:
    task = asyncio.create_task(
        getattr(NamedMap, method)(
            w.cache,
            *args,
            max_entries=options.pop("max_entries", 10),
            max_bytes=options.pop("max_bytes", 10000),
            **options,
        )
    )
    await asyncio.wait_for(w.sent.wait(), 1)
    w.sent.clear()
    return task


@pytest.mark.asyncio
@pytest.mark.parametrize("reverse", [False, True])
async def test_java_strings_nulls_and_stable_ties(transport: Transport, reverse: bool) -> None:
    w = transport
    task = await submit(w, "entries_by", Extractors.identity(), reverse=reverse)
    encode = w.serializer.serialize
    for key, value in (("z", "same"), ("b", "\ue000"), ("n", None), ("a", "\U00010000"), ("c", "same")):
        w.row(encode(key), encode(value))
    assert not task.done()
    w.finish()
    rows = await task
    assert [r.key for r in rows] == (["b", "a", "c", "z", "n"] if reverse else ["n", "c", "z", "a", "b"])
    assert len(w.filters) == 1 and not w.observers


@pytest.mark.asyncio
async def test_callback_waits_for_terminal_and_has_private_rows(transport: Transport) -> None:
    w = transport
    seen = []

    def compare(a: Any, b: Any) -> int:
        seen.append((a.value[:], b.value[:]))
        a.value.append("mutated")
        return 0

    task = await submit(w, "entries_ordered", None, compare)
    encode = w.serializer.serialize
    for key in ("z", "a"):
        w.row(encode(key), encode(["owned"]))
    await asyncio.sleep(0)
    assert not seen and not task.done()
    w.finish()
    result = await task
    assert [r.key for r in result] == ["a", "z"]
    assert all(r.value == ["owned"] for r in result) and seen


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["terminal", "duplicate", "capacity", "cancel"])
async def test_no_partial_results_or_callbacks(transport: Transport, failure: str) -> None:
    w = transport
    compare = MagicMock(return_value=0)
    task = await submit(w, "entries_ordered", None, compare, max_entries=1 if failure == "capacity" else 10)
    encode = w.serializer.serialize
    w.row(encode("a"), encode("first"))
    error: type[BaseException] = ValueError
    if failure == "terminal":
        w.finish(ValueError("late failure"))
    elif failure == "cancel":
        task.cancel()
        error = asyncio.CancelledError
    else:
        w.row(encode("a" if failure == "duplicate" else "b"), encode("second"))
        if failure == "capacity":
            error = BufferError
    with pytest.raises(error):
        await task
    compare.assert_not_called()
    assert not w.observers


@pytest.mark.asyncio
async def test_invalid_compare_and_deadline(transport: Transport) -> None:
    w = transport
    task = await submit(w, "entries_ordered", None, lambda a, b: True)
    encode = w.serializer.serialize
    for key in ("a", "b"):
        w.row(encode(key), encode(None))
    w.finish()
    with pytest.raises(TypeError, match="int"):
        await task
    async with request_timeout(0.03):
        task = await submit(w, "entries_ordered")
        with pytest.raises(TimeoutError):
            await task
    assert not w.observers
