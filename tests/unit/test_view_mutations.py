# Copyright (c) 2026, 2027, Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Scope guard, admission, exact identities and uncertain outcomes on either protocol."""

import asyncio
from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import AsyncMock

import pytest

from coherence import (
    Extractors,
    Filters,
    MapEntry,
    NamedMap,
    Processors,
    ViewCapacityError,
    ViewStatus,
    ViewWriteError,
    pof,
    request_timeout,
)
from coherence.cache_service_messages_v1_pb2 import ExecuteRequest, NamedCacheResponse
from coherence.common_messages_v1_pb2 import BinaryKeyAndValue
from coherence.processor import CompositeProcessor
from tests.unit import test_writable_view as writable
from tests.unit.test_pof_controls import factories, unpack
from tests.unit.test_view import Source

source = writable.source
pytestmark = pytest.mark.asyncio


async def start(src: Source, predicate: Any, *, proposed: bool = False, **kwargs: Any) -> Any:
    constructor = NamedMap.proposed_view if proposed else NamedMap.updating_view
    task = asyncio.create_task(constructor(src.cache, predicate, **kwargs))
    await src.subscribe()
    src.rows.finish()
    return await task


async def recover(src: Source, view: Any) -> None:
    await src.query()
    src.row("fresh", "new")
    src.rows.finish()
    await view.wait_ready()
    assert await view.get("fresh") == "new"


def row(src: Source, key: Any, value: Any) -> MapEntry[Any, Any]:
    entry = MapEntry(key, value)
    entry._key_bytes = src.rows.serializer.serialize_key(key)
    return entry


async def test_current_guard_preserves_null_and_never_trusts_snapshot(source: Source) -> None:
    check = Filters.equals(Extractors.identity(), "old")
    view = await start(source, check)
    check.value = "tampered"
    send = source.cache.invoke
    send.side_effect = [[True, None], [None, None], False]
    assert await view.put("a", None) and not await view.remove("b")
    assert await view.invoke("c", Processors.extract()) is False
    guard = Filters.present().And(Filters.equals(Extractors.identity(), "old"))
    encode = source.rows.serializer.serialize_control
    for call, action in zip(
        send.await_args_list,
        (
            Processors.nop().when(guard).and_then(Processors.conditional_put(guard, None)),
            Processors.nop().when(guard).and_then(Processors.conditional_remove(guard)),
            Processors.extract().when(guard),
        ),
        strict=True,
    ):
        assert encode(call.args[1]) == encode(action)
    assert await view.size() == 0
    await source.close_view(view)


async def test_proposal_preflight_and_key_guard(source: Source) -> None:
    n = pof.Int32 if source.rows.serializer.format == "pof" else int
    identity = Extractors.identity()
    key = Filters.equals(Extractors.key(), "k")
    rule = Filters.between(identity, n(1), n(4), include_upper_bound=False).And(key)
    view = await start(source, rule, proposed=True)
    assert not hasattr(view, "invoke") and not hasattr(view, "invoke_all")
    key.value = "other"
    for value in [None, True, "1", n(0), n(4), 2**40]:
        with pytest.raises(ValueError):
            await view.put_all([("k", n(1)), ("b", value)])
    send = source.cache.invoke
    send.assert_not_called()
    send.side_effect = [[True, None], [None, None], [True, None]]
    assert await view.put("k", n(3))
    assert not await view.put("b", n(1))
    assert await view.remove("k")
    encode = source.rows.serializer.serialize_control
    original = Filters.equals(Extractors.key(), "k")
    valid = Filters.between(identity, n(1), n(4), include_upper_bound=False).And(original)
    for call, guard in zip(send.await_args_list, (original, original, Filters.present().And(valid)), strict=True):
        mark, change = call.args[1].processors
        assert encode(mark.filter) == encode(change.filter) == encode(guard)
    await source.close_view(view)


async def test_java_string_order_and_unsupported_proposals(source: Source) -> None:
    identity = Extractors.identity()
    check = Filters.less(identity, "\ue000")
    for invalid in (
        Filters.present(),
        Filters.always(),
        Filters.equals("title", "x"),
        Filters.equals(identity, True),
        check.Or(Filters.equals(Extractors.key(), "k")),
        Filters.like(identity, "%"),
    ):
        with pytest.raises(ValueError):
            await NamedMap.proposed_view(source.cache, invalid)
    assert not source.ids
    view = await start(source, check, proposed=True)
    source.cache.invoke.return_value = [True, None]
    assert await view.put("a", "\U00010000")
    with pytest.raises(ValueError):
        await view.put("a", "\ue000")
    await source.close_view(view)


async def test_batch_captures_pairs_before_value_encoding(source: Source, monkeypatch: pytest.MonkeyPatch) -> None:
    view = await writable.open_view(source, Filters.always())
    entries = {"a": "first", "b": "second"}
    codec = source.rows.serializer
    encode = codec.serialize_control

    def replace_later_value(control: object, **options: Any) -> bytes:
        if isinstance(control, CompositeProcessor):
            entries["b"] = "changed"
        return encode(control, **options)

    monkeypatch.setattr(codec, "serialize_control", replace_later_value)
    source.cache.invoke.side_effect = [[True, None], [True, None]]
    assert await view.put_all(entries) == (True, True)
    assert entries["b"] == "changed"
    key, prepared = source.cache.invoke.await_args_list[-1].args
    expected = Processors.nop().when(Filters.always()).and_then(Processors.conditional_put(Filters.always(), "second"))
    assert key == "b" and prepared.agent == encode(expected)
    await source.close_view(view)


async def test_prepared_batch_detaches_and_prevents_duplicate_targets(source: Source) -> None:
    view = await writable.open_view(source, Filters.always())
    codec = source.rows.serializer
    source.cache.invoke_all = AsyncMock()
    assert await view.put_all([]) == ()
    assert await view.invoke_all(Processors.nop(), keys=iter(())) == ()
    assert await view.clear(keys=[]) == ()
    with pytest.raises(ValueError, match="Duplicate"):
        await view.put_all([("a", "x"), ("a", "y")])
    with pytest.raises(ValueError, match="Duplicate"):
        await view.invoke_all(Processors.nop(), keys=["a", "a"])
    with pytest.raises(ValueError):
        await view.invoke_all(Processors.nop(), keys=[], filter=Filters.always())
    with pytest.raises(ValueError):
        await view.clear(filter=Filters.for_keys(Filters.always(), ["a"]))
    source.cache.invoke_all.assert_not_called()
    source.cache.invoke.assert_not_called()
    left, right = (pof.Int32(1), pof.Int64(1)) if codec.format == "pof" else (True, 1)
    value = ["original"]

    async def change(*args: Any) -> list[Any]:
        value.clear()
        return [True, None]

    source.cache.invoke.side_effect = change
    assert await view.put_all([(left, "first"), (right, value)]) == (True, True)
    key, agent = source.cache.invoke.await_args_list[-1].args
    assert codec.serialize_key(key) == codec.serialize_key(right)
    v0, v1 = factories(codec)
    expected = (
        Processors.nop().when(Filters.always()).and_then(Processors.conditional_put(Filters.always(), ["original"]))
    )
    assert v0.invoke_request(key, agent).processor == codec.serialize_control(expected)
    assert unpack(v1.invoke_request(key, agent), ExecuteRequest()).agent == codec.serialize_control(expected)
    with pytest.raises(ValueError, match="target changed"):
        v0.invoke_request(left, agent)
    await source.close_view(view)


async def test_capacity_preflight_and_ambiguous_prefix(source: Source) -> None:
    view = await start(source, Filters.present(), max_entries=3)
    with pytest.raises(ViewCapacityError):
        await view.put_all({str(i): "v" for i in range(4)})
    source.cache.invoke.assert_not_called()
    source.cache.invoke.side_effect = [[None, None], TimeoutError("lost reply"), [True, None]]
    with pytest.raises(ViewWriteError) as failure:
        await view.put_all([("a", "x"), ("b", "y"), ("c", "z")])
    assert failure.value.decisions == (False,) and isinstance(failure.value.__cause__, TimeoutError)
    assert view.status == ViewStatus.RECOVERING
    await recover(source, view)
    assert source.cache.invoke.await_count == 2
    await source.close_view(view)


@pytest.mark.parametrize("problem", ["wrong", "duplicate", "error", "bad-decision"])
async def test_partial_stream_never_replayed(source: Source, problem: str) -> None:
    view = await start(source, Filters.present())

    async def replies() -> AsyncIterator[MapEntry[Any, Any]]:
        yield row(source, "a", [True, None] if problem == "bad-decision" else None)
        if problem == "error":
            raise RuntimeError("terminal error")
        yield row(source, "b" if problem == "bad-decision" else "a" if problem == "duplicate" else "x", [False, None])

    source.cache.invoke_all = AsyncMock(return_value=replies())
    with pytest.raises(ViewWriteError) as failure:
        if problem == "bad-decision":
            await view.clear(keys=["a", "b"])
        else:
            await view.invoke_all(Processors.extract(), keys=["a", "b"])
    assert [(r.key, r.value) for r in failure.value.results] == [("a", True if problem == "bad-decision" else None)]
    await recover(source, view)
    source.cache.invoke_all.assert_awaited_once()
    await source.close_view(view)


async def test_filter_rechecked_on_entry_and_clear_uses_no_cache_clear(source: Source) -> None:
    view = await start(source, Filters.equals(Extractors.identity(), "old"))
    extra = Filters.equals(Extractors.key(), "a")

    async def replies() -> AsyncIterator[MapEntry[Any, Any]]:
        yield row(source, "a", [None, None])

    call = source.cache.invoke_all = AsyncMock(return_value=replies())
    assert await view.clear(filter=extra) == ()
    scope = Filters.equals(Extractors.identity(), "old").And(extra)
    guard = Filters.present().And(scope)
    encode = source.rows.serializer.serialize_control
    assert call.await_args is not None
    assert call.await_args.kwargs["keys"] is None
    assert encode(call.await_args.kwargs["filter"]) == encode(scope)
    mark, remove = call.await_args.args[0].processors
    assert encode(mark.filter) == encode(remove.filter) == encode(guard)
    source.cache.clear.assert_not_called()
    source.cache.truncate.assert_not_called()
    await source.close_view(view)


@pytest.mark.parametrize("cancel", [True, False])
async def test_cancel_or_deadline_retires_only_admitting_generation(source: Source, cancel: bool) -> None:
    view = await start(source, Filters.present())
    sent = asyncio.Event()

    async def held(*args: Any) -> None:
        sent.set()
        await asyncio.Future()

    source.cache.invoke.side_effect = held
    async with request_timeout(3 if cancel else 0.08):
        task = asyncio.create_task(view.put_all({"a": "x", "b": "x"}))
        await sent.wait()
        if cancel:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            with pytest.raises(ViewWriteError) as failure:
                await task
            assert isinstance(failure.value.__cause__, TimeoutError)
    await recover(source, view)
    source.cache.invoke.assert_awaited_once()
    await source.close_view(view)


async def test_v1_mismatched_decision_key_rejected(source: Source) -> None:
    codec = source.rows.serializer
    _, factory = factories(codec)
    op = factory.invoke_request("a", Processors.extract())
    resp = NamedCacheResponse()
    resp.message.Pack(BinaryKeyAndValue(key=codec.serialize_key("b"), value=codec.serialize("bad")))
    with pytest.raises(ValueError, match="Unexpected key"):
        op._next(resp)


@pytest.mark.parametrize("close", [True, False])
async def test_batch_stops_between_rows_after_close_or_recovery(source: Source, close: bool) -> None:
    view = await start(source, Filters.present())
    sent, reply = asyncio.Event(), asyncio.Event()

    async def first(*args: Any) -> list[Any]:
        sent.set()
        await reply.wait()
        return [True, None]

    source.cache.invoke.side_effect = first
    pending = asyncio.create_task(view.put_all([("a", "first"), ("b", "unsent")]))
    await asyncio.wait_for(sent.wait(), 1)
    if close:
        await source.close_view(view)
    else:
        view._gap()
        await recover(source, view)
    reply.set()
    with pytest.raises(ViewWriteError) as failure:
        await asyncio.wait_for(pending, 1)
    assert failure.value.decisions == (True,)
    source.cache.invoke.assert_awaited_once()
    if not close:
        assert await view.get("fresh") == "new"
        assert view.metrics.resync_count == 1
        await source.close_view(view)
