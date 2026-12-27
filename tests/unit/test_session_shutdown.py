# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

import asyncio
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import grpc
import pytest
from grpc import ChannelConnectivity as State

from coherence import Options, Session
from coherence.event import MapListener
from coherence.event import SessionLifecycleEvent as Lifecycle
from coherence.messages_pb2 import MapEventResponse


@pytest.mark.asyncio
@pytest.mark.parametrize("disconnect", [False, True])
async def test_close_drains_state_change_even_after_disconnect_timeout(disconnect: bool) -> None:
    watching, shutdown, deliver, drained = (asyncio.Event() for _ in range(4))
    state = State.READY
    channel = MagicMock()
    channel.get_state.side_effect = lambda connect: state
    channel.close = AsyncMock(side_effect=shutdown.set)

    async def state_change(previous: State) -> None:
        nonlocal state
        if disconnect and previous == State.READY:
            state = State.TRANSIENT_FAILURE
            return
        watching.set()
        # The native completion can arrive after channel.close() has returned.
        await deliver.wait()
        drained.set()

    channel.wait_for_state_change = state_change
    with patch("coherence.client.grpc.aio.insecure_channel", return_value=channel):
        session = Session(Options(session_disconnect_seconds=0.05))

    closed = MagicMock()
    session.on(Lifecycle.CLOSED, closed)
    async with asyncio.timeout(3):
        await watching.wait()
        first = None if disconnect else asyncio.create_task(session.close())
        await shutdown.wait()
        second = asyncio.create_task(session.close())
        await asyncio.sleep(0)  # Let the second caller join the pending shutdown.
        assert not second.done()
        if first is not None:
            assert not first.done()
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
        deliver.set()
        await second
        assert drained.is_set()
        await session.close()
    channel.close.assert_awaited_once()
    closed.assert_called_once_with()


@pytest.mark.asyncio
async def test_listener_can_close_its_own_session() -> None:
    with (
        patch("coherence.client.grpc.aio.insecure_channel") as connect,
        patch("coherence.client.watch_channel_state", new_callable=AsyncMock),
        patch("coherence.event._MapEventsManagerV0._ensure_stream", new_callable=AsyncMock),
        patch("coherence.event._MapEventsManagerV0._send", new_callable=AsyncMock),
    ):
        connect.return_value.close = AsyncMock()
        session = Session()
        cache: Any = await session.get_cache("events")

        async def close_on_insert(event: Any) -> None:
            await session.close()

        await cache.add_map_listener(MapListener().on_inserted(close_on_insert), "key")
        manager = cache._events_manager
        async with asyncio.timeout(3):
            await manager._deliver(MapEventResponse(id=1, key=manager._serializer.serialize("key")))
            await manager._worker
        assert session.closed and cache.released


@pytest.fixture
def grpc_address() -> Iterator[str]:
    with ThreadPoolExecutor(max_workers=1) as executor:
        server = grpc.server(executor)
        port = server.add_insecure_port("127.0.0.1:0")
        server.start()
        try:
            yield f"127.0.0.1:{port}"
        finally:
            server.stop(None).wait()


def test_grpc_completions_do_not_cross_closed_loops(grpc_address: str) -> None:
    # grpc.aio shares a completion queue across loops. Drive it again immediately
    # after closing each session's loop, as in function-scoped async tests.
    errors: list[dict[str, Any]] = []

    async def connect(address: str) -> None:
        async with asyncio.timeout(5):
            session = Session(Options(address=address))
            try:
                await session.channel.channel_ready()
            finally:
                await session.close()

    for _ in range(12):
        loop = asyncio.new_event_loop()
        loop.set_exception_handler(lambda _, context: errors.append(context))
        try:
            loop.run_until_complete(connect(grpc_address))
        finally:
            loop.close()
    assert not errors


@pytest.mark.asyncio
async def test_close_with_retained_completed_call(grpc_address: str) -> None:
    # A completed RPC can still hold a reference to the native channel. Keep
    # the call alive past close to ensure cleanup never depends on finalizers.
    session = Session(Options(address=grpc_address))
    async with asyncio.timeout(5):
        await session.channel.channel_ready()
        call = session.channel.unary_unary("/example/unknown")(b"")
        with pytest.raises(grpc.aio.AioRpcError) as error:
            await call
        assert error.value.code() == grpc.StatusCode.UNIMPLEMENTED
        await session.close()
        assert call.done()
