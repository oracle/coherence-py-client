# Copyright (c) 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Maintained definitions use one negotiated binding and never reinstall themselves."""

import asyncio

import pytest

from coherence import Aggregators, Extractors, Filters, Session, WriteOutcomeUnknown
from coherence import _extend_operations as op
from coherence import _extend_wire as wire
from coherence import _pof, extend_trace, pof
from coherence.client import OperationNotSupportedError
from coherence.serialization import PofSerializer
from tests.unit.test_extend import CONNECTED, Peer, downgrade, extend_options
from tests.unit.test_extend_connectivity import negotiated
from tests.unit.test_extend_listeners import managed


async def opened(monkeypatch: pytest.MonkeyPatch, response: bytes = CONNECTED):
    peer = Peer()
    monkeypatch.setattr(asyncio, "open_connection", peer.connect)
    peer.feed(response)
    peer.reply(0, 4, 2, pof.Int32(2), kind=12)
    session = await Session.create(extend_options())
    peer.reply(2, session.capabilities.extend_cache_service_version, 3, "channel:7#NamedCacheProtocol")
    peer.reply(0, 4, 4, pof.Int32(7), kind=14)
    cache = await session.get_cache("test")
    peer.wrote.clear()
    return peer, session, cache


@pytest.mark.asyncio
@pytest.mark.parametrize("summed", [False, True])
async def test_frozen_definition_and_exact_results(monkeypatch: pytest.MonkeyPatch, summed: bool) -> None:
    peer, session, cache = await opened(monkeypatch)
    async with managed(session):
        codec = PofSerializer()
        predicate = Filters.greater(Extractors.identity(), pof.Int64(10))
        agent = Aggregators.long_sum(Extractors.identity()) if summed else Aggregators.count()
        definition = cache.continuous_aggregation(agent, predicate)
        fields = op.ints(1) + op.inline(codec.serialize_control(predicate))
        fields += op.ints(2) + op.inline(codec.serialize_control(agent))
        predicate.value = pof.Int64(99)
        for sequence, method, action in [
            (5, definition.register, 1),
            (6, definition.query, 3),
            (7, definition.remove, 2),
        ]:
            value = pof.Int64(9007199254740993) if summed else pof.Int32(2)
            peer.reply(7, 13, sequence, pof.Binary(codec.serialize(value)) if action == 3 else None)
            assert await method() == (value if action == 3 else None)
            packet = op.ints(7, 62, 13, 0, _pof._INT64, sequence) + fields
            assert peer.sent[-1] == wire.packet(packet + op.ints(4, _pof._INT32, action, -1))
        assert session.capabilities.supports("continuous_aggregation")
        assert len(peer.sent) == 7


@pytest.mark.asyncio
async def test_trace_precedes_operation(monkeypatch: pytest.MonkeyPatch) -> None:
    peer, session, cache = await opened(monkeypatch)
    async with managed(session):
        definition = cache.continuous_aggregation(Aggregators.count())
        peer.reply(7, 13, 5, None)
        parent = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
        with extend_trace(parent, "python=test"):
            await definition.register()
        suffix = op.ints(3) + _pof.encode_raw({"traceparent": parent, "tracestate": "python=test"})
        assert peer.sent[-1].endswith(suffix + op.ints(4, _pof._INT32, 1, -1))


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [10, 11, 12])
async def test_legacy_connection_remains_usable(monkeypatch: pytest.MonkeyPatch, version: int) -> None:
    peer, session, cache = await opened(monkeypatch, downgrade(NamedCacheProtocol=version))
    async with managed(session):
        definition = cache.continuous_aggregation(Aggregators.count())
        for operation in (definition.register, definition.query, definition.remove):
            with pytest.raises(OperationNotSupportedError, match="NamedCache 13"):
                await operation()
        assert len(peer.sent) == 4 and not session.capabilities.supports("continuous_aggregation")
        peer.reply(7, version, 5, pof.Int32(42))
        assert await cache.size() == 42


@pytest.mark.asyncio
async def test_invalid_definitions_do_not_dispatch(monkeypatch: pytest.MonkeyPatch) -> None:
    peer, session, cache = await opened(monkeypatch)
    async with managed(session):
        for agent in (Aggregators.max("amount"), Aggregators.sum("amount"), Aggregators.double_sum("amount")):
            with pytest.raises(ValueError, match="Unsupported continuous"):
                cache.continuous_aggregation(agent)
        with pytest.raises(ValueError, match="predicate"):
            cache.continuous_aggregation(Aggregators.count(), Filters.for_keys(Filters.always(), ["a"]))
        assert len(peer.sent) == 4


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "summed,value", [(False, None), (False, pof.Int64(2)), (True, pof.Int32(2)), (True, True), (True, "2")]
)
async def test_wrong_result_width_or_shape(monkeypatch: pytest.MonkeyPatch, summed: bool, value: object) -> None:
    peer, session, cache = await opened(monkeypatch)
    async with managed(session):
        agent = Aggregators.long_sum(Extractors.identity()) if summed else Aggregators.count()
        peer.reply(7, 13, 5, pof.Binary(PofSerializer().serialize(value)))
        with pytest.raises(ValueError, match="aggregate result"):
            await cache.continuous_aggregation(agent).query()
        assert len(peer.sent) == 5


@pytest.mark.asyncio
@pytest.mark.parametrize("summed,value", [(False, pof.Int32(0)), (True, None), (True, pof.Int64(-(1 << 63)))])
async def test_empty_and_signed_results(monkeypatch: pytest.MonkeyPatch, summed: bool, value: object) -> None:
    peer, session, cache = await opened(monkeypatch)
    async with managed(session):
        agent = Aggregators.long_sum(Extractors.identity()) if summed else Aggregators.count()
        peer.reply(7, 13, 5, pof.Binary(PofSerializer().serialize(value)))
        result = await cache.continuous_aggregation(agent).query()
        assert result == value and type(result) is type(value)


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["register", "query", "remove"])
@pytest.mark.parametrize("failure", ["cancel", "eof", "id", "trailing", "value", "rejected", "truncated"])
async def test_unconfirmed_operation_never_replays(
    monkeypatch: pytest.MonkeyPatch, operation: str, failure: str
) -> None:
    peer, session, cache = await opened(monkeypatch)
    async with managed(session), asyncio.timeout(2):
        definition = cache.continuous_aggregation(Aggregators.count())
        task = asyncio.create_task(getattr(definition, operation)())
        await peer.wrote.wait()
        if failure == "cancel":
            task.cancel()
        elif failure == "eof":
            peer.reader.feed_eof()
        else:
            result = op.binary(PofSerializer().serialize(pof.Int32(1))) if operation == "query" else op.ints(_pof._NULL)
            body = op.ints(7, 0, 13, 0, _pof._INT64, 6 if failure == "id" else 5)
            if failure in ("rejected", "truncated"):
                body += op.ints(1, _pof._TRUE) + (op.ints(3, _pof._NULL, -1) if failure == "rejected" else b"")
            else:
                body += op.ints(3) + (op.ints(_pof._INT32, 7) if failure == "value" else result) + op.ints(-1)
                if failure == "trailing":
                    body += b"\x00"
            peer.feed(body)
        if failure == "cancel":
            with pytest.raises(asyncio.CancelledError) as interrupted:
                await task
            assert isinstance(interrupted.value.__cause__, WriteOutcomeUnknown) == (operation != "query")
        else:
            error = (
                WriteOutcomeUnknown
                if operation != "query"
                else (ValueError, RuntimeError, ConnectionError, asyncio.IncompleteReadError)
            )
            with pytest.raises(error):
                await task
        assert peer.closed and len(peer.sent) == 5
        assert not session.capabilities.supports("continuous_aggregation")


@pytest.mark.asyncio
async def test_queued_cancel_and_release_do_not_change_shared_state(monkeypatch: pytest.MonkeyPatch) -> None:
    peer, session, cache = await opened(monkeypatch)
    async with managed(session), asyncio.timeout(2):
        definition = cache.continuous_aggregation(Aggregators.count())
        peer.draining.clear()
        occupied = asyncio.create_task(cache.size())
        await peer.wrote.wait()
        pending = asyncio.create_task(definition.register())
        await asyncio.sleep(0)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError) as error:
            await pending
        assert error.value.__cause__ is None and len(peer.sent) == 5
        peer.reply(7, 13, 5, pof.Int32(42))
        peer.draining.set()
        assert await occupied == 42
        await cache.release()
        for operation in (definition.register, definition.query, definition.remove):
            with pytest.raises(RuntimeError, match="released"):
                await operation()
        assert len(peer.sent) == 6  # one-way release, no implicit removal


@pytest.mark.asyncio
async def test_rebind_rechecks_protocol_and_never_registers_implicitly(monkeypatch: pytest.MonkeyPatch) -> None:
    peer, session, cache = await opened(monkeypatch)
    async with managed(session), asyncio.timeout(2):
        definition = cache.continuous_aggregation(Aggregators.count())
        pending = asyncio.create_task(definition.register())
        await peer.wrote.wait()
        peer.reader.feed_eof()
        with pytest.raises(WriteOutcomeUnknown):
            await pending
        old = negotiated(response=downgrade(NamedCacheProtocol=12))
        fresh = negotiated(response=CONNECTED)
        peers = iter((old, fresh))
        monkeypatch.setattr(asyncio, "open_connection", lambda host, port: next(peers).connect(host, port))
        for operation in (definition.register, definition.query, definition.remove):
            with pytest.raises(OperationNotSupportedError):
                await operation()
        assert len(old.sent) == 2
        assert not session.capabilities.supports("continuous_aggregation")
        old.reader.feed_eof()
        with pytest.raises(ConnectionError):
            await cache.size()
        fresh.reply(2, 2, 3, "channel:7#NamedCacheProtocol")
        fresh.reply(0, 4, 4, pof.Int32(7), kind=14)
        fresh.reply(7, 13, 5, pof.Binary(PofSerializer().serialize(pof.Int32(0))))
        assert await definition.query() == pof.Int32(0)
        assert fresh.sent[-1].endswith(op.ints(4, _pof._INT32, 3, -1))
        assert len(fresh.sent) == 5 and session.capabilities.supports("continuous_aggregation")
