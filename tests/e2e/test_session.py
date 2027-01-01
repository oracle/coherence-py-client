# Copyright (c) 2023, 2026, Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

import asyncio
import os
from asyncio import Event
from time import time
from typing import Final

import pytest

import tests
from coherence import NamedCache, NamedMap, Options, Session
from coherence.event import MapLifecycleEvent, SessionLifecycleEvent

EVENT_TIMEOUT: Final[float] = 10.0


@pytest.mark.asyncio
async def test_basics() -> None:
    """Test initial session state and post-close invocations raise error"""

    session: Session = await tests.get_session()

    def check_basics() -> None:
        assert session.scope == Options.DEFAULT_SCOPE
        assert session.format == Options.DEFAULT_FORMAT
        assert session.session_id is not None
        assert session.options is not None

        assert session.options.session_disconnect_timeout_seconds == Options.DEFAULT_SESSION_DISCONNECT_TIMEOUT

        if Options.ENV_REQUEST_TIMEOUT in os.environ:
            assert session.options.request_timeout_seconds == float(os.environ.get(Options.ENV_REQUEST_TIMEOUT, "-1"))
        else:
            assert session.options.request_timeout_seconds == Options.DEFAULT_REQUEST_TIMEOUT

        assert session.options.ready_timeout_seconds == Options.DEFAULT_READY_TIMEOUT
        assert session.options.format == Options.DEFAULT_FORMAT
        assert session.options.scope == Options.DEFAULT_SCOPE
        assert session.options.address == Options.DEFAULT_ADDRESS

    check_basics()
    assert session.channel is not None
    assert session.is_ready()
    assert not session.closed

    cache = await session.get_cache("cache")
    assert cache is not None
    assert isinstance(cache, NamedCache)

    map_local = await session.get_map("map")
    assert map_local is not None
    assert isinstance(map_local, NamedMap)

    await session.close()
    await asyncio.sleep(0.1)

    check_basics()
    assert session.channel is None
    assert not session.is_ready()
    assert session.closed

    with pytest.raises(RuntimeError):
        await cache.size()

    with pytest.raises(RuntimeError):
        await map_local.size()

    with pytest.raises(RuntimeError):
        await session.get_cache("cache")

    with pytest.raises(RuntimeError):
        await session.get_map("map")

    with pytest.raises(RuntimeError):
        session.on(SessionLifecycleEvent.CLOSED, lambda: None)


@pytest.mark.asyncio
async def test_cache_release_event() -> None:
    await _validate_cache_event(MapLifecycleEvent.RELEASED)


@pytest.mark.asyncio
async def test_cache_destroy_event() -> None:
    await _validate_cache_event(MapLifecycleEvent.DESTROYED)


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol", [0, 1])
async def test_readiness_reconnect(test_session: Session, protocol: int) -> None:
    from tests.readiness import readiness

    if protocol and test_session._protocol_version == 0:
        pytest.skip("CacheService v1 is not available on this server")
    await readiness(test_session.options, protocol, "test")


async def _validate_cache_event(lifecycle_event: MapLifecycleEvent) -> None:
    session: Session = await tests.get_session()
    cache: NamedCache[str, str] = await session.get_cache("test-" + str(int(time() * 1000)))
    name: str = "UNSET"
    event: Event = Event()

    def callback(n: str) -> None:
        nonlocal name
        name = n
        event.set()

    session.on(lifecycle_event, callback)

    try:
        await cache.put("A", "B")
        await cache.put("C", "D")
        assert await cache.size() == 2

        if lifecycle_event == MapLifecycleEvent.RELEASED:
            await cache.release()
        else:
            await cache.destroy()

        await tests.wait_for(event, EVENT_TIMEOUT)

        assert name == cache.name
        assert cache.released

        if lifecycle_event == MapLifecycleEvent.DESTROYED:
            assert cache.destroyed
        else:
            assert not cache.destroyed

        assert not cache.active
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_messaging_uses_session_channel(test_session: Session) -> None:
    """Run the same service negotiation over the plaintext and mTLS fixtures."""
    from coherence.client import OperationNotSupportedError

    if test_session._protocol_version == 0:
        with pytest.raises(OperationNotSupportedError):
            await test_session._messaging.open("QueueService")
        return
    stream, same = await asyncio.gather(
        test_session._messaging.open("QueueService"), test_session._messaging.open("QueueService")
    )
    assert stream is same and not stream.closed
    await test_session.close()
    assert stream.closed
