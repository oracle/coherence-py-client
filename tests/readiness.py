# Copyright (c) 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Bounded transport outages without stopping a shared Coherence service."""

import asyncio
from contextlib import AsyncExitStack
from copy import copy
from typing import Any
from uuid import uuid4

import grpc

from coherence import Filters, NearCacheOptions, Options, Session
from coherence.event import MapListener
from coherence.event import SessionLifecycleEvent as Lifecycle


class Relay:
    """Forward opaque TCP bytes; TLS remains end to end with the real proxy."""

    def __init__(self, address: str):
        host, port = address.rsplit(":", 1)
        self._upstream = (host, int(port))
        self._enabled = True
        self._generation = 0
        self._writers: set[asyncio.StreamWriter] = set()
        self._tasks: set[asyncio.Task[Any]] = set()

    async def start(self) -> str:
        self._server = await asyncio.start_server(self._connected, "127.0.0.1", 0)
        return f"127.0.0.1:{self._server.sockets[0].getsockname()[1]}"

    def _connected(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.create_task(self._accept(reader, writer))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    @staticmethod
    async def _copy(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()

    async def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        pair = [writer]
        pumps: list[asyncio.Task[None]] = []
        generation = self._generation
        try:
            if not self._enabled:
                return
            self._writers.add(writer)
            upstream, output = await asyncio.open_connection(*self._upstream)
            pair.append(output)
            self._writers.add(output)
            if not self._enabled or generation != self._generation:
                return
            pumps = [asyncio.create_task(self._copy(reader, output)), asyncio.create_task(self._copy(upstream, writer))]
            await asyncio.wait(pumps, return_when=asyncio.FIRST_COMPLETED)
        except (ConnectionError, OSError):
            pass  # Expected when this owned relay interrupts a connection.
        finally:
            for pump in pumps:
                pump.cancel()
            await asyncio.gather(*pumps, return_exceptions=True)
            for endpoint in pair:
                endpoint.close()
            await asyncio.gather(*(endpoint.wait_closed() for endpoint in pair), return_exceptions=True)
            self._writers.difference_update(pair)

    async def pause(self) -> None:
        self._enabled = False
        self._generation += 1
        writers = tuple(self._writers)
        for writer in writers:
            writer.close()
        await asyncio.gather(*(writer.wait_closed() for writer in writers), return_exceptions=True)

    def resume(self) -> None:
        self._enabled = True

    async def close(self) -> None:
        self._server.close()
        await self.pause()
        await self._server.wait_closed()
        # Closing the sockets drains their handlers. Do not cancel a handler
        # that is already awaiting its own socket cleanup in a finally block.
        async with asyncio.timeout(5):
            while self._tasks:
                tasks = tuple(self._tasks)
                await asyncio.gather(*tasks)
                self._tasks.difference_update(tasks)
        assert not self._tasks and not self._writers


def configured(source: Options, address: str, ready: float) -> Options:
    # Preserve TLS, authority, scope and serializers while isolating the tested
    # deadlines from CI's intentionally generous environment defaults.
    options = copy(source)
    options._address = address
    options._ready_timeout_seconds = ready
    options._request_timeout_seconds = 5
    options._session_disconnect_timeout_seconds = 20
    return options


async def readiness(source: Options, protocol: int, service: str) -> None:
    before = asyncio.all_tasks()
    async with asyncio.timeout(40), AsyncExitStack() as cleanup:
        relay = Relay(source.address)
        address = await relay.start()
        cleanup.push_async_callback(relay.close)

        async def connect(ready: float, *, direct: bool = False) -> Session:
            options = configured(source, source.address if direct else address, ready)
            session = await Session.create(options) if protocol and not direct else Session(options)
            cleanup.push_async_callback(session.close)
            assert session.format == source.format and session._protocol_version == (0 if direct else protocol)
            return session

        waiting, fast, closing, peer = (
            await connect(10),
            await connect(0),
            await connect(10),
            await connect(0, direct=True),
        )
        name = f"{service}-readiness-{uuid4().hex}"
        cache, fast_cache, closing_cache, observer = (
            await waiting.get_cache(name),
            await fast.get_cache(name),
            await closing.get_cache(name),
            await peer.get_cache(name),
        )
        await observer.put("key", "before")
        near = await cache.near(NearCacheOptions(mode="invalidate", high_units=10, ttl=60000))
        cleanup.push_async_callback(near.close)
        assert await near.get("key") == "before"
        assert await near.get("key") == "before"

        key_events: asyncio.Queue[Any] = asyncio.Queue()
        filter_events: asyncio.Queue[Any] = asyncio.Queue()
        removed_events: asyncio.Queue[Any] = asyncio.Queue()
        key_listener = MapListener().on_any(key_events.put_nowait)
        filter_listener = MapListener().on_any(filter_events.put_nowait)
        removed_listener = MapListener().on_any(removed_events.put_nowait)
        await cache.add_map_listener(key_listener, "key")
        await fast_cache.add_map_listener(filter_listener, Filters.always())
        await cache.add_map_listener(removed_listener, "key")
        await cache.remove_map_listener(removed_listener, "key")

        disconnected = [asyncio.Event() for _ in range(3)]
        reconnected = [asyncio.Event() for _ in range(2)]
        for session, event in zip((waiting, fast, closing), disconnected, strict=True):
            session.on(Lifecycle.DISCONNECTED, event.set)
        waiting.on(Lifecycle.RECONNECTED, reconnected[0].set)
        fast.on(Lifecycle.RECONNECTED, reconnected[1].set)
        callback_reads: asyncio.Queue[Any] = asyncio.Queue()

        async def read_on_reconnect() -> None:
            callback_reads.put_nowait(await cache.get("key"))

        waiting.on(Lifecycle.RECONNECTED, read_on_reconnect)
        await relay.pause()
        async with asyncio.timeout(10):
            await asyncio.gather(*(event.wait() for event in disconnected))
        assert not waiting.is_ready() and not closing.is_ready()
        assert fast.is_ready()  # Legacy zero-ready mode admits fail-fast RPCs.

        pending = asyncio.create_task(cache.get("key"))
        cancelled = asyncio.create_task(cache.put("cancelled", "unexpected"))
        close_waiter = asyncio.create_task(closing_cache.put("closed", "unexpected"))
        try:
            await asyncio.sleep(0)
            assert not pending.done() and not close_waiter.done()
            cancelled.cancel()
            try:
                await cancelled
                raise AssertionError("Readiness cancellation was swallowed")
            except asyncio.CancelledError:
                pass
            async with asyncio.timeout(1):
                try:
                    await fast_cache.put("failfast", "unexpected")
                    raise AssertionError("Fail-fast write succeeded during the held outage")
                except grpc.aio.AioRpcError as error:
                    assert error.code() == grpc.StatusCode.UNAVAILABLE
                except ConnectionError:
                    assert protocol == 1
                await closing.close()
                try:
                    await close_waiter
                    raise AssertionError("Closed-session readiness wait succeeded")
                except RuntimeError as error:
                    assert "closed" in str(error).lower()
            await observer.put("key", "during")
            assert await observer.get("key") == "during"
            assert not pending.done()
            relay.resume()
            async with asyncio.timeout(12):
                assert await pending == "during"
                await asyncio.gather(*(event.wait() for event in reconnected))
                assert await callback_reads.get() == "during"
                # A connectivity notification is not a listener-recovery ACK.
                await asyncio.gather(cache._events_manager._wait_ready(), fast_cache._events_manager._wait_ready())
            assert await waiting.get_cache(name) is cache and await fast.get_cache(name) is fast_cache
            assert await near.get("key") == "during"
            assert cache._events_manager._ready.is_set() and fast_cache._events_manager._ready.is_set()
            await observer.put("key", "after")
            async with asyncio.timeout(5):
                assert (await key_events.get()).new == "after"
                assert (await filter_events.get()).new == "after"
            assert await near.get("key") == "after"
            assert key_events.empty() and filter_events.empty() and removed_events.empty()
            for key in ("cancelled", "closed", "failfast"):
                assert not await observer.contains_key(key)
            await cache.put("reuse", "ok")
            assert await observer.get("reuse") == "ok"
            assert removed_events.empty()
        finally:
            for task in (pending, cancelled, close_waiter):
                task.cancel()
            await asyncio.gather(pending, cancelled, close_waiter, return_exceptions=True)
            relay.resume()
        await observer.clear()
    assert not [
        task
        for task in asyncio.all_tasks() - before
        if "_consume_request_iterator" in getattr(task.get_coro(), "__qualname__", "")
    ]
    print(f"verified readiness v{protocol} {source.format} to {service}")
