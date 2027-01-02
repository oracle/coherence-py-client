# Copyright (c) 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

import asyncio
from contextlib import asynccontextmanager
from typing import AsyncIterator
from unittest.mock import AsyncMock, MagicMock, patch

import grpc
import pytest
from grpc import ChannelConnectivity as State

from coherence import Options, Session, request_timeout
from coherence.client import NamedCacheClient, NamedCacheClientV1, _wait_for_cache, watch_channel_state
from coherence.event import SessionLifecycleEvent


@asynccontextmanager
async def disconnected(timeout: float = 0.05) -> AsyncIterator[Session]:
    with (
        patch("coherence.client.grpc.aio.insecure_channel") as connect,
        patch("coherence.client.watch_channel_state", new_callable=AsyncMock),
    ):
        connect.return_value.close = AsyncMock()
        session = Session(Options(ready_timeout_seconds=timeout, request_timeout_seconds=0.05))
        await session._set_ready(False)
        try:
            yield session
        finally:
            await session.close()


@pytest.mark.asyncio
async def test_repeated_disconnected_state_is_idempotent() -> None:
    async with disconnected() as session:
        await asyncio.wait_for(session._set_ready(False), 0.1)
        assert not session.is_ready()


@pytest.mark.asyncio
async def test_all_readiness_waiters_resume_together() -> None:
    async with disconnected(1) as session:
        waiters = [asyncio.create_task(session._wait_for_ready()) for _ in range(8)]
        try:
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            await session._set_ready(True)
            results = await asyncio.wait_for(asyncio.gather(*waiters, return_exceptions=True), 0.2)
            assert results == [None] * 8
        finally:
            for waiter in waiters:
                waiter.cancel()
            await asyncio.gather(*waiters, return_exceptions=True)


@pytest.mark.asyncio
async def test_close_wakes_readiness_waiter() -> None:
    async with disconnected(5) as session:
        waiter = asyncio.create_task(session._wait_for_ready())
        try:
            await asyncio.sleep(0)
            await session.close()
            with pytest.raises(RuntimeError, match="closed"):
                await asyncio.wait_for(asyncio.shield(waiter), 0.1)
        finally:
            waiter.cancel()
            await asyncio.gather(waiter, return_exceptions=True)


@pytest.mark.asyncio
async def test_cancelled_and_expired_waiters_do_not_poison_reuse() -> None:
    async with disconnected() as session:
        cancelled = asyncio.create_task(session._wait_for_ready())
        await asyncio.sleep(0)
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        with pytest.raises(TimeoutError):
            await session._wait_for_ready()
        await session._set_ready(True)
        await session._wait_for_ready()


@pytest.mark.asyncio
async def test_fail_fast_does_not_wait_for_v1_subscription_recovery() -> None:
    async with disconnected(0) as session:
        cache = NamedCacheClientV1("readiness", session, session._serializer)
        try:
            cache._events_manager._ready.clear()
            with pytest.raises(ConnectionError, match="ready|recover"):
                await _wait_for_cache(cache)
        finally:
            await cache.release()


@pytest.mark.asyncio
async def test_positive_readiness_waits_for_subscription_ack() -> None:
    async with disconnected() as session:
        cache = NamedCacheClientV1("readiness", session, session._serializer)
        await session._set_ready(True)
        cache._events_manager._ready.clear()
        waiter = asyncio.create_task(_wait_for_cache(cache))
        try:
            await asyncio.sleep(0)
            assert not waiter.done()
            cache._events_manager._ready.set()
            await waiter
        finally:
            waiter.cancel()
            await asyncio.gather(waiter, return_exceptions=True)
            await cache.release()


@pytest.mark.asyncio
async def test_transient_ready_pulse_does_not_admit_waiter() -> None:
    async with disconnected(1) as session:
        waiter = asyncio.create_task(session._wait_for_ready())
        try:
            await asyncio.sleep(0)
            await session._set_ready(True)
            await session._set_ready(False)
            await asyncio.sleep(0)
            assert not waiter.done()
            await session._set_ready(True)
            await asyncio.wait_for(waiter, 0.2)
        finally:
            waiter.cancel()
            await asyncio.gather(waiter, return_exceptions=True)


@pytest.mark.asyncio
async def test_disconnect_notification_observes_closed_admission_gate() -> None:
    async with disconnected() as session:
        state = State.READY
        session.channel.get_state.side_effect = lambda connect: state  # type: ignore[attr-defined]

        async def advance(previous: State) -> None:
            nonlocal state
            state = State.IDLE if previous == State.READY else State.SHUTDOWN

        session.channel.wait_for_state_change = advance  # type: ignore[method-assign]
        observed = []
        session.on(SessionLifecycleEvent.DISCONNECTED, lambda: observed.append(session.is_ready()))
        await watch_channel_state(session)
        assert observed == [False]


@pytest.mark.asyncio
@pytest.mark.parametrize("cache_type", [NamedCacheClient, NamedCacheClientV1])
async def test_cancel_before_admission_never_encodes_mutation(cache_type: type) -> None:
    async with disconnected(1) as session:
        cache = cache_type("readiness", session, session._serializer)
        try:
            with patch.object(
                cache._request_factory, "put_request", side_effect=ValueError("encoding reached")
            ) as encode:
                pending = asyncio.create_task(cache.put("key", "value"))
                await asyncio.sleep(0)
                assert not pending.done()
                encode.assert_not_called()
                pending.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await pending
                encode.assert_not_called()
                await session._set_ready(True)
                with pytest.raises(ValueError, match="encoding reached"):
                    await cache.put("key", "value")
                encode.assert_called_once()
        finally:
            await cache.release()


@pytest.mark.asyncio
async def test_request_timeout_does_not_replace_readiness_budget() -> None:
    async with disconnected(1) as session:
        cache = NamedCacheClientV1("readiness", session, session._serializer)
        await session._set_ready(True)
        cache._events_manager._ready.clear()
        async with request_timeout(0.001):
            pending = asyncio.create_task(_wait_for_cache(cache))
        try:
            await asyncio.sleep(0.01)
            assert not pending.done()
            cache._events_manager._ready.set()
            await pending
        finally:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
            await cache.release()


@pytest.mark.asyncio
@pytest.mark.parametrize("readiness", [0, 1])
async def test_remote_stream_completion_leaves_no_request_iterator(readiness: int) -> None:
    async def respond(requests, context):
        async for request in requests:
            yield request
            return

    server = grpc.aio.server()
    server.add_generic_rpc_handlers(
        (grpc.method_handlers_generic_handler("readiness", {"echo": grpc.stream_stream_rpc_method_handler(respond)}),)
    )
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()
    before = asyncio.all_tasks()
    session = Session(Options(address=f"127.0.0.1:{port}", ready_timeout_seconds=readiness))
    leaked = []
    try:
        rpc = session.channel.stream_stream("/readiness/echo")(wait_for_ready=readiness > 0)
        async with asyncio.timeout(1):
            await rpc.write(b"one")
            assert await rpc.read() == b"one"
            assert await rpc.read() is grpc.aio.EOF
        rpc.cancel()
        await asyncio.sleep(0)
        leaked = [
            task
            for task in asyncio.all_tasks() - before
            if "_consume_request_iterator" in getattr(task.get_coro(), "__qualname__", "")
        ]
        assert not leaked
    finally:
        for task in leaked:
            task.cancel()
        await asyncio.gather(*leaked, return_exceptions=True)
        await session.close()
        await server.stop(None)


@pytest.mark.asyncio
async def test_relay_close_drains_connections_accepted_during_cleanup() -> None:
    from tests.readiness import Relay

    relay = Relay("127.0.0.1:1")
    relay._server = MagicMock(wait_closed=AsyncMock())
    first, second = asyncio.Event(), asyncio.Event()
    late = asyncio.Event()

    async def accept(reader, writer):
        if reader == "first":
            await first.wait()
            relay._connected("late", None)  # type: ignore[arg-type]
        else:
            late.set()
            await second.wait()

    with patch.object(relay, "_accept", side_effect=accept):
        relay._connected("first", None)  # type: ignore[arg-type]
        closing = asyncio.create_task(relay.close())
        try:
            await asyncio.sleep(0)
            first.set()
            await asyncio.wait_for(late.wait(), 1)
            await asyncio.sleep(0)
            assert not closing.done()
            second.set()
            await asyncio.wait_for(closing, 1)
            assert not relay._tasks
        finally:
            first.set()
            second.set()
            await asyncio.gather(closing, *relay._tasks, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("event", [SessionLifecycleEvent.CONNECTED, SessionLifecycleEvent.RECONNECTED])
async def test_connected_callback_can_wait_for_readiness(event: SessionLifecycleEvent) -> None:
    async with disconnected() as session:
        state = State.READY
        session.channel.get_state.side_effect = lambda connect: state  # type: ignore[attr-defined]

        async def advance(previous: State) -> None:
            nonlocal state
            state = next(changes)

        changes = iter([State.IDLE, State.READY, State.SHUTDOWN])
        session.channel.wait_for_state_change = advance  # type: ignore[method-assign]
        admitted = []

        async def on_connected() -> None:
            await session._wait_for_ready()
            admitted.append(session.is_ready())

        session.on(event, on_connected)
        await watch_channel_state(session)
        assert admitted == [True]


@pytest.mark.asyncio
async def test_fail_fast_connected_stream_repair_still_waits_for_ack() -> None:
    async with disconnected(0) as session:
        cache = NamedCacheClientV1("readiness", session, session._serializer)
        await session._set_ready(True)
        cache._events_manager._ready.clear()
        pending = asyncio.create_task(_wait_for_cache(cache))
        try:
            await asyncio.sleep(0)
            assert not pending.done()
            cache._events_manager._ready.set()
            await pending
        finally:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
            await cache.release()


@pytest.mark.asyncio
@pytest.mark.parametrize("cache_type", [NamedCacheClient, NamedCacheClientV1])
async def test_is_ready_rejects_release_before_and_during_admission(cache_type: type) -> None:
    async with disconnected(1) as session:
        cache = cache_type("readiness", session, session._serializer)
        with patch.object(cache._request_factory, "is_ready_request", side_effect=AssertionError) as request:
            pending = asyncio.create_task(cache.is_ready())
            try:
                await asyncio.sleep(0)
                assert not pending.done()
                await cache.release()
                await session._set_ready(True)
                with pytest.raises(RuntimeError, match="released"):
                    await pending
                with pytest.raises(RuntimeError, match="released"):
                    await cache.is_ready()
                request.assert_not_called()
            finally:
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
                await cache.release()


@pytest.mark.asyncio
async def test_v1_is_ready_waits_for_repair_before_reporting_storage_readiness() -> None:
    async with disconnected(1) as session:
        cache = NamedCacheClientV1("readiness", session, session._serializer)
        await session._set_ready(True)
        cache._events_manager._ready.clear()
        with patch.object(cache._request_factory, "is_ready_request") as request:
            request.return_value.dispatch = AsyncMock()
            request.return_value.result.return_value = False
            cancelled = asyncio.create_task(cache.is_ready())
            await asyncio.sleep(0)
            cancelled.cancel()
            with pytest.raises(asyncio.CancelledError):
                await cancelled
            pending = asyncio.create_task(cache.is_ready())
            try:
                await asyncio.sleep(0)
                request.assert_not_called()
                cache._events_manager._ready.set()
                assert await pending is False
                request.return_value.dispatch.assert_awaited_once_with(cache._stream_handler)
            finally:
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
                await cache.release()


@pytest.mark.asyncio
@pytest.mark.parametrize("timeout, error", [(0, ConnectionError), (0.02, TimeoutError)])
async def test_v1_is_ready_does_not_dispatch_when_disconnected(timeout: float, error: type[Exception]) -> None:
    async with disconnected(timeout) as session:
        cache = NamedCacheClientV1("readiness", session, session._serializer)
        cache._events_manager._ready.clear()
        try:
            with patch.object(cache._request_factory, "is_ready_request", side_effect=AssertionError) as request:
                with pytest.raises(error):
                    await cache.is_ready()
                request.assert_not_called()
        finally:
            await cache.release()
