# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

import asyncio
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest
from grpc import ChannelConnectivity as State

from coherence import Session
from coherence.client import watch_channel_state
from coherence.event import SessionLifecycleEvent as Lifecycle


def session_with_channel(timeout: float = 30) -> MagicMock:
    session = MagicMock(spec=Session)
    session.options.session_disconnect_timeout_seconds = timeout
    session._emitter = AsyncMock()
    return session


@pytest.mark.asyncio
async def test_quick_reconnect_preserves_session_and_resets_deadline() -> None:
    session = session_with_channel()
    transitions = iter(
        [
            (State.CONNECTING, 0),
            (State.READY, 40),  # Initial connection has no disconnect deadline.
            (State.TRANSIENT_FAILURE, 41),
            (State.CONNECTING, 41.050),
            (State.READY, 41.060),
            (State.IDLE, 70),
            (State.CONNECTING, 80),
            (State.READY, 90),
        ]
    )
    state, elapsed = next(transitions)
    session.channel.get_state.side_effect = lambda connect: state
    loop = asyncio.get_running_loop()
    start = loop.time()

    async def advance(previous: State) -> None:
        nonlocal state, elapsed
        assert previous == state
        try:
            state, elapsed = next(transitions)
        except StopIteration:
            raise asyncio.CancelledError()

    session.channel.wait_for_state_change = advance
    with patch.object(loop, "time", lambda: start + elapsed), patch("time.time", lambda: start + elapsed):
        await watch_channel_state(session)

    session.close.assert_not_awaited()
    assert session._emitter.emit_async.await_args_list == [
        call(Lifecycle.CONNECTED.value),
        call(Lifecycle.DISCONNECTED.value),
        call(Lifecycle.RECONNECTED.value),
        call(Lifecycle.DISCONNECTED.value),
        call(Lifecycle.RECONNECTED.value),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("intermediate", [False, True])
async def test_disconnect_expires_without_another_state_change(intermediate: bool) -> None:
    timeout = 0.05
    session = session_with_channel(timeout)
    state = State.READY
    session.channel.get_state.side_effect = lambda connect: state
    waiting = asyncio.Event()
    shutdown = asyncio.Event()
    session.close.side_effect = shutdown.set

    async def advance(previous: State) -> None:
        nonlocal state
        if previous == State.READY:
            state = State.TRANSIENT_FAILURE
        elif intermediate and previous == State.TRANSIENT_FAILURE:
            state = State.CONNECTING
        else:
            waiting.set()
            await shutdown.wait()

    session.channel.wait_for_state_change = advance
    # Scheduling the intermediate transition must not consume the outage
    # budget. Advance to the deadline once the final watch is pending.
    # Keep a real-time escape for the outer watchdog if setup stalls.
    loop = asyncio.get_running_loop()
    clock = loop.time
    start = clock()
    watchdog = 1.0

    def watch_time() -> float:
        now = clock()
        if now >= start + watchdog:
            return now
        return start + timeout if waiting.is_set() else start

    with patch.object(loop, "time", watch_time):
        await asyncio.wait_for(watch_channel_state(session), watchdog)
    assert waiting.is_set()
    session.close.assert_awaited_once_with()
    assert session._emitter.emit_async.await_args_list == [
        call(Lifecycle.CONNECTED.value),
        call(Lifecycle.DISCONNECTED.value),
    ]


@pytest.mark.asyncio
async def test_shutdown_during_outage_does_not_lock_readiness_twice() -> None:
    session = session_with_channel()
    state = State.READY
    session.channel.get_state.side_effect = lambda connect: state

    async def advance(previous: State) -> None:
        nonlocal state
        state = State.IDLE if previous == State.READY else State.SHUTDOWN

    session.channel.wait_for_state_change = advance
    await watch_channel_state(session)
    assert session._set_ready.await_args_list == [call(True), call(False)]
    session.close.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_repeated_non_ready_states_share_one_deadline() -> None:
    session = session_with_channel()
    loop = asyncio.get_running_loop()
    now = loop.time()
    state = State.READY
    session.channel.get_state.side_effect = lambda connect: state

    async def advance(previous: State) -> None:
        nonlocal state, now
        if previous == State.READY:
            state = State.TRANSIENT_FAILURE
        elif previous == State.TRANSIENT_FAILURE:
            now += 20
            state = State.CONNECTING
        elif previous == State.CONNECTING:
            now += 10
            state = State.IDLE
        else:
            pytest.fail("A new outage deadline was started for an intermediate state")

    session.channel.wait_for_state_change = advance
    with patch.object(loop, "time", lambda: now):
        await watch_channel_state(session)

    session.close.assert_awaited_once_with()
    assert state == State.IDLE
