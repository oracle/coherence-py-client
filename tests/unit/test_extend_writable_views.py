# Copyright (c) 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Exercise native view mutations with delayed admission, replies and events."""

import asyncio
from dataclasses import dataclass
from typing import Any

import pytest
import pytest_asyncio

from coherence import Extractors, Filters, NamedCache, Processors, Session, ViewWriteError, ViewWriteResult
from coherence import _extend_operations as op
from coherence import _pof, pof
from coherence._view_write import mutation, returning
from coherence.serialization import PofSerializer
from tests.unit.test_extend import DOWNGRADED, Script, extend_options, public_cache
from tests.unit.test_extend_listeners import managed
from tests.unit.test_extend_operations import page

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def peer(monkeypatch: pytest.MonkeyPatch) -> Script:
    stub = Script(DOWNGRADED)
    monkeypatch.setattr(asyncio, "open_connection", stub.connect)
    stub.replies.extend([(reply(5),), (reply(6),), (page(7),)])
    return stub


def reply(sequence: int, value: object = None) -> bytes:
    return op.ints(7, 0, 10, 0, _pof._INT64, sequence, 3) + _pof.encode_raw(value) + op.ints(-1)


def result(*values: Any) -> pof.Binary:
    return pof.Binary(_pof.encode(pof.ObjectArray(values)))


async def test_frozen_key_guard_and_prior_null_without_matching_local_row(peer: Script) -> None:
    session, cache = await public_cache(peer)
    async with managed(session):
        guard = Filters.equals(Extractors.key(), "west")
        view = await cache.writable_view(guard)
        guard.value = "east"
        peer.replies.append((reply(8, result(True, None, pof.ObjectArray((True, None)))),))
        assert await view.put_returning("west", "v") == ViewWriteResult(True, True, None)
        assert await view.snapshot() == ()
        codec = PofSerializer()
        expected = Filters.equals(Extractors.key(), "west")
        action = returning(Filters.present().And(expected), mutation(expected, "v"))
        key = op.Key.freeze(codec, "west")
        assert peer.sent[7] == op.invoke(key, op.inline(codec.serialize_control(action))).packet(7, 10, 8)
        peer.replies.append((reply(9, result(None, None)),))
        assert not await view.remove("east")
        assert len(peer.sent) == 9
        peer.replies.extend([(reply(10),), (reply(11),)])
        await view.close()


async def test_proposal_ttl_uses_validated_frame_and_frozen_target(peer: Script) -> None:
    session, cache = await public_cache(peer)
    async with managed(session):
        view = await cache.proposed_view(Filters.greater(Extractors.identity(), pof.Int32(0)))
        with pytest.raises(ValueError):
            await view.put_all([("one", pof.Int32(1)), ("two", pof.Int32(-1))], ttl=5)
        with pytest.raises(ValueError):
            await view.put_returning("one", pof.Int32(2), ttl=-1)
        assert len(peer.sent) == 7
        peer.replies.append((reply(8),))
        assert await view.put("one", pof.Int32(42), ttl=100)
        target = op.Key.freeze(PofSerializer(), "one")
        assert peer.sent[7] == op.put(target, _pof.encode(pof.Int32(42)), 100).packet(7, 10, 8)
        peer.replies.extend([(reply(9),), (reply(10),)])
        await view.close()


@pytest.mark.parametrize("method", ["remove", "invoke", "put_returning", "timed", "clear", "invoke_all"])
async def test_read_only_while_waiting_for_transport(peer: Script, method: str) -> None:
    session, cache = await public_cache(peer)
    async with managed(session):
        if method == "timed":
            proposals = await cache.proposed_view(Filters.equals(Extractors.identity(), "v"))
            view: Any = proposals
            call = proposals.put("k", "v", ttl=-1)
        else:
            view = await cache.updating_view(Filters.present())
            args = {
                "remove": ("k",),
                "invoke": ("k", Processors.nop()),
                "put_returning": ("k", "v"),
                "clear": (),
                "invoke_all": (Processors.nop(),),
            }
            call = getattr(view, method)(*args[method])
        async with getattr(session, "_lock"):
            task = asyncio.create_task(call)
            while not getattr(session, "_pending"):
                await asyncio.sleep(0)
            view.make_read_only()
        with pytest.raises(PermissionError):
            await task
        assert view.ready and view.read_only and len(peer.sent) == 7
        peer.replies.extend([(reply(9),), (reply(10),)])
        await view.close()


async def test_stale_write_stops_even_if_view_ready_again(peer: Script, monkeypatch: pytest.MonkeyPatch) -> None:
    session, cache = await public_cache(peer)
    async with managed(session):
        view = await cache.writable_view(Filters.always())
        run = getattr(session, "_run")
        entered = asyncio.Event()
        resume = asyncio.Event()

        async def delayed(*args: Any) -> Any:
            if not entered.is_set():
                entered.set()
                await resume.wait()
            return await run(*args)

        monkeypatch.setattr(session, "_run", delayed)
        task = asyncio.create_task(view.put("k", "stale"))
        await entered.wait()
        # Let the recovery query complete before the old submission resumes.
        peer.replies.append((page(8, "restored"),))
        view._gap()
        await view.wait_ready()
        resume.set()
        with pytest.raises(ConnectionError, match="generation"):
            await task
        assert len(peer.sent) == 8 and await view.contains_key("restored")
        peer.replies.extend([(reply(10, result(True, None)),), (reply(11),), (reply(12),)])
        assert await view.put("k", "current")
        await view.close()


async def test_close_while_queued_does_not_remove_from_the_source(peer: Script) -> None:
    session, cache = await public_cache(peer)
    async with managed(session):
        view = await cache.writable_view(Filters.always())
        async with getattr(session, "_lock"):
            task = asyncio.create_task(view.remove("k"))
            while not getattr(session, "_pending"):
                await asyncio.sleep(0)
            close = asyncio.create_task(view.close())
            while view.ready:
                await asyncio.sleep(0)
            peer.replies.extend([(reply(9),), (reply(10),)])
        with pytest.raises(RuntimeError, match="closed"):
            await task
        await close
        assert len(peer.sent) == 9 and cache.active
        assert all(op.ints(7, 12, 10) in request for request in peer.sent[7:])


async def test_read_only_after_dispatch_keeps_confirmed_batch_prefix(peer: Script) -> None:
    session, cache = await public_cache(peer)
    async with managed(session):
        view = await cache.writable_view(Filters.always())
        peer.wrote.clear()
        task = asyncio.create_task(view.put_all({"a": "one", "b": "two"}))
        await peer.wrote.wait()
        view.make_read_only()
        peer.feed(reply(8, result(True, None)))
        with pytest.raises(ViewWriteError) as failure:
            await task
        assert isinstance(failure.value.__cause__, PermissionError)
        assert failure.value.decisions == (True,)
        assert view.ready and len(peer.sent) == 8
        peer.replies.extend([(reply(9),), (reply(10),)])
        await view.close()


@pytest.mark.parametrize(
    "bad",
    [
        result(True, None),
        result(True, None, [True, None]),
        result(True, None, pof.ObjectArray((None, None))),
        result(None, "excluded", pof.ObjectArray((True, None))),
        result(True, None, pof.ObjectArray((True, False))),
    ],
)
async def test_invalid_prior_result_requires_rescan_without_replay(peer: Script, bad: pof.Binary) -> None:
    session, cache = await public_cache(peer)
    async with managed(session):
        view = await cache.writable_view(Filters.always())
        peer.replies.extend([(reply(8, bad),), (page(9, "later"),), (reply(10),), (reply(11),)])
        with pytest.raises(ValueError):
            await view.put_returning("k", "applied?")
        await view.wait_ready()
        assert await view.contains_key("later") and not await view.contains_key("k")
        assert view.metrics.resync_count == 1
        assert op.ints(7, op.QUERY, 10) in peer.sent[8]
        await view.close()


@pytest.mark.parametrize("replace_pair", [False, True])
async def test_batch_binds_all_keys_before_serializing_the_first_value(peer: Script, replace_pair: bool) -> None:
    @dataclass(unsafe_hash=True)
    class Item:
        name: str

    second = Item("b")
    pairs: list[tuple[Any, Any]] = [("a", Item("one")), (second, "two")]

    def encode(writer: pof.PofWriter, value: Item) -> None:
        if value.name == "one":
            second.name = "other"
            if replace_pair:
                pairs[1] = ("foreign", "replacement")
        writer.write_string(0, value.name)

    ctx = pof.PofContext()
    ctx.register(10123, Item, read=lambda reader: Item(reader.read_string(0) or ""), write=encode)
    session = await Session.create(extend_options(pof_context=ctx))
    async with managed(session):
        peer.ensure("channel:7#NamedCacheProtocol")
        cache: NamedCache[Any, Any] = await session.get_cache("test")
        view = await cache.writable_view(Filters.always())
        peer.replies.extend([(reply(i, result(True, None)),) for i in (8, 9)])
        assert await view.put_all(pairs) == (True, True)
        assert (pairs[1][0] == "foreign") is replace_pair and second.name == "other"
        codec = PofSerializer(ctx)
        expected = op.inline(codec.serialize_control(mutation(Filters.always(), "two")))
        assert peer.sent[8] == op.invoke(op.Key.freeze(codec, Item("b")), expected).packet(7, 10, 9)
        peer.replies.extend([(reply(10),), (reply(11),)])
        await view.close()


async def test_revocation_stops_filtered_processor_continuation(peer: Script) -> None:
    session, cache = await public_cache(peer)
    async with managed(session):
        view = await cache.updating_view(Filters.present())
        peer.wrote.clear()
        task = asyncio.create_task(view.invoke_all(Processors.extract()))
        await peer.wrote.wait()
        view.make_read_only()
        # The first fragment was admitted. A cookie would start another mutation.
        peer.feed(page(8, "confirmed", invoke=True, cookie=b"next"))
        peer.replies.extend([(page(10),), (reply(11),), (reply(12),)])
        with pytest.raises(ViewWriteError) as failure:
            await task
        assert isinstance(failure.value.__cause__, PermissionError)
        assert [row.key for row in failure.value.results] == ["confirmed"]
        await view.wait_ready()
        assert len(peer.sent) == 9 and op.ints(7, op.QUERY, 10) in peer.sent[8]
        await view.close()
