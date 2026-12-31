# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Test write admission, previous membership and failed mode replacement without a server."""

import asyncio
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from coherence import Extractors as X
from coherence import Filters as F
from coherence import KeyView, NamedMap, Processors, ViewStatus, ViewWriteResult, pof
from coherence._view_write import Proposal, outcome
from coherence.cache_service_messages_v1_pb2 import PutRequest
from coherence.event import MapLifecycleEvent
from coherence.processor import _TimedValue
from tests.unit import test_view_mutations as mutations
from tests.unit import test_writable_view as writable
from tests.unit.test_pof_controls import factories, unpack
from tests.unit.test_view import Source

source = writable.source
pytestmark = pytest.mark.asyncio


async def test_prior_membership_and_uncertain_outcome(source: Source) -> None:
    view = await writable.open_view(source, F.always())
    send = source.cache.invoke
    send.side_effect = [
        [None, None, [True, None]],
        [True, None, [True, None]],
        [True, "v", [True, None]],
        [None, None, [None, None]],
        [None, "foreign", [None, None]],
    ]
    assert await view.put_returning("a", None) == ViewWriteResult(True, False, None)
    assert await view.put_returning("a", "v") == ViewWriteResult(True, True, None)
    assert await view.remove_returning("a") == ViewWriteResult(True, True, "v")
    assert await view.remove_returning("a") == ViewWriteResult(False, False, None)
    with pytest.raises(ValueError):
        await view.put_returning("a", "v")
    assert not view.ready and send.await_count == 5
    await mutations.recover(source, view)
    assert send.await_count == 5
    await source.close_view(view)


async def test_guarded_expiry_and_read_only(source: Source) -> None:
    source.cache._default_expiry = 60000
    view = await writable.open_view(source, F.always())
    for call in [view.put("k", 1), view.put_returning("k", 1), view.put_all([("k", 1)]), view.put("k", 1, ttl=-1)]:
        with pytest.raises(ValueError, match="expiry"):
            await call
    source.cache.invoke.assert_not_called()
    source.cache.invoke.return_value = [True, None]
    assert await view.put("k", "v", ttl=0)
    alias = view
    view.make_read_only()
    alias.make_read_only()
    assert alias.read_only and view.ready
    source.manager._emitter.emit(MapLifecycleEvent.TRUNCATED.value, "events")
    await mutations.recover(source, view)
    for attempt in [
        alias.put("k", 1),
        alias.put_all([]),
        view.remove("a"),
        view.remove_returning("a"),
        alias.put_returning("a", 1),
        view.invoke("a", Processors.nop()),
        view.invoke_all(Processors.nop()),
        view.clear(),
    ]:
        with pytest.raises(PermissionError):
            await attempt
    assert source.cache.invoke.await_count == 1
    await source.close_view(view)


async def test_expiry_only_for_unconditional_proposals(source: Source) -> None:
    source.cache._default_expiry = -1
    source.cache.put = AsyncMock()
    identity = X.identity()
    scope = F.is_in(identity, {"a", "b"}).Or(F.equals(identity, "c"))
    view = await mutations.start(source, scope, proposed=True)
    with pytest.raises(ValueError):
        await view.put_returning("k", "a")
    with pytest.raises(ValueError):
        await view.put_all([("a", "b"), ("b", "bad")])
    source.cache.put.assert_not_called()
    assert await view.put_all([("a", "b"), ("b", "c")]) == (True, True)
    assert await view.put("z", "a", ttl=1700)
    a, b = factories(source.rows.serializer)
    for call, ttl in zip(source.cache.put.await_args_list, [-1, -1, 1700], strict=True):
        packet = call.args[1]
        assert call.kwargs["ttl"] == ttl and isinstance(packet, _TimedValue)
        assert packet.key == source.rows.serializer.serialize_key(call.args[0])
        for request in (
            a.put_request(call.args[0], packet, ttl),
            unpack(b.put_request(call.args[0], packet, ttl), PutRequest()),
        ):
            assert (request.key, request.value, request.ttl) == (packet.key, packet.frame, ttl)
        for factory in (a, b):
            with pytest.raises(ValueError, match="changed"):
                factory.put_request("changed", packet, ttl)
    source.cache.invoke.assert_not_called()
    await source.close_view(view)


async def test_preflight_revocation_and_failed_replacement(source: Source) -> None:
    view = await writable.open_view(source, F.always())

    def entries() -> Any:
        yield "key", "a"
        view.make_read_only()

    with pytest.raises(PermissionError):
        await view.put_all(entries())
    source.cache.invoke.assert_not_called()
    with patch.object(KeyView, "_start", AsyncMock(side_effect=ConnectionError("unavailable"))):
        with pytest.raises(ConnectionError):
            await view.to_keys()
    assert view.ready and view.read_only and view.status == ViewStatus.READY
    await source.close_view(view)


async def test_revocation_after_admission(source: Source) -> None:
    view = await writable.open_view(source, F.always())
    sent = asyncio.Event()
    resume = asyncio.Event()

    async def reply(*args: Any) -> Any:
        sent.set()
        await resume.wait()
        return [True, None]

    source.cache.invoke.side_effect = reply
    task = asyncio.create_task(view.put("a", "v"))
    await asyncio.wait_for(sent.wait(), 1)
    view.make_read_only()
    resume.set()
    assert await task
    with pytest.raises(PermissionError):
        await view.put("b", "w")
    await source.close_view(view)


async def test_record_predicate_validation(source: Source) -> None:
    portable = source.rows.serializer.format == "pof"
    for bad in (
        F.equals("a.b", 1),
        F.equals(X.identity(), 1),
        F.equals(X.key(), "k"),
        F.greater(X.pof([1, 2], pof.Int32), pof.Int32(0)),
    ):
        with pytest.raises((TypeError, ValueError)):
            await NamedMap.proposed_view(source.cache, bad, record=True)
    assert not source.ids
    if portable:
        plan = Proposal(F.equals(X.pof(0, pof.Int64), pof.Int64(2)), pof=True, record=True)
        wrong: Any
        for wrong in (None, pof.Int32(2), 2, {}):
            with pytest.raises(ValueError):
                plan.validate(wrong)
    else:
        scope = F.equals("n", 1).Or(F.equals("label", "ok"))
        plan = Proposal(scope, pof=False, record=True)
        plan.validate({"n": 2, "label": "ok"})
        for invalid in [
            {"n": 1},
            {"n": 2, "label": None},
            {"n": True, "label": "ok"},
            {"n": 1, "label": "ok", "@class": "foreign"},
        ]:
            with pytest.raises(ValueError):
                plan.validate(invalid)


async def test_invalid_prior_states() -> None:
    for invalid in [
        False,
        [],
        [1, None, [True, None]],
        [None, None, [True, None]],
        [True, None, [None, None]],
        [True, None, [True, True]],
    ]:
        with pytest.raises(ValueError):
            outcome(invalid, existing_only=True)
