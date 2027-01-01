# Copyright (c) 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Two Java/Python queue endpoints on the storage member from extend_proof."""

import asyncio
import socket
from contextlib import AsyncExitStack
from dataclasses import replace
from typing import Any

import pytest

import coherence
from coherence import (
    OperationNotSupportedError,
    QueueLifecycleEvent,
    Session,
    VerifiedExtendQueue,
    WriteOutcomeUnknown,
    pof,
)

Peer = asyncio.subprocess.Process


async def step(peer: Peer, command: str, expected: bytes = b"QUEUE") -> None:
    assert peer.stdin and peer.stdout
    peer.stdin.write(command.encode() + b"\n")
    await peer.stdin.drain()
    assert (await peer.stdout.readline()).strip() == expected


async def ordering(session: Session, peer: Peer) -> None:
    for name in ("paged", "ordinary", "undeclared"):
        with pytest.raises(OperationNotSupportedError):
            await session.get_queue(name)
    with pytest.raises(OperationNotSupportedError):
        await session.get_paged_queue("paged")
    with pytest.raises(OperationNotSupportedError):
        await session.get_cache("fifo")
    fifo: Any = await session.get_queue("fifo")
    deque: Any = await session.get_deque("δ-billing")
    assert await fifo.peek() == pof.Int64(9007199254740993)
    assert await fifo.append(pof.Int64(9007199254740995)) == 1
    assert await deque.prepend(pof.Int64(9007199254740997)) == -1
    assert await deque.append(pof.Int64(9007199254740999)) == 1
    bounded: Any = await session.get_queue("bounded")
    assert await bounded.peek() == "java"
    assert not await bounded.offer("x" * 8192)
    assert await bounded.append("x" * 8192) is None
    assert await bounded.offer("python")
    records: Any = await session.get_queue("records")
    row = await records.poll()
    assert row.tenant == "queue"
    assert row.number == 9007199254740993
    assert await records.offer(replace(row, number=9007199254740995))
    await step(peer, "ordered")
    assert await fifo.poll() == pof.Int64(9007199254740995)
    assert await deque.peek_tail() == pof.Int64(42)
    assert await deque.poll_head() == pof.Int64(71)
    assert await deque.poll() == pof.Int64(9007199254740997)
    assert await deque.poll_tail() == pof.Int64(42)
    assert await fifo.peek() is None
    assert await fifo.poll() is None
    assert await deque.poll_tail() is None
    assert await bounded.is_empty()
    print("Verified Java and Python FIFO and deque order, associated QueueKeys, capacity refusal and empty polls")


async def expiry(session: Session, peer: Peer) -> None:
    queue: Any = await session.get_queue("expiry")
    assert await queue.append(pof.Int64(86), ttl=1000) == 0
    assert await queue.offer(pof.Int64(88))
    assert await queue.append(pof.Int64(87), ttl=-1) == 2
    assert await queue.peek() == pof.Int64(86)
    # Let Java observe backing key removal before comparing the indexed head.
    await step(peer, "short")
    assert await queue.peek() == pof.Int64(88)
    await step(peer, "default")
    assert await queue.poll() == pof.Int64(87)
    assert await queue.is_empty()
    print("Verified queue positive, default and never expiry with Java backing key readback")


async def lifecycle(first: Session, second: Session, peer: Peer) -> None:
    queue: Any = await first.get_queue("life")
    alias: Any = await first.get_queue("life")
    other: Any = await second.get_queue("life")
    assert queue is alias and queue is not other
    assert await queue.offer(pof.Int64(0))
    await alias.release()
    assert queue.released
    fresh: Any = await first.get_queue("life")
    await alias.release()
    assert fresh is not queue and await fresh.peek() == pof.Int64(0)
    await fresh.clear()
    assert await other.is_empty()
    observed: asyncio.Queue[QueueLifecycleEvent] = asyncio.Queue()
    other.on(QueueLifecycleEvent.TRUNCATED, lambda name: observed.put_nowait(QueueLifecycleEvent.TRUNCATED))
    other.on(QueueLifecycleEvent.DESTROYED, lambda name: observed.put_nowait(QueueLifecycleEvent.DESTROYED))
    assert await fresh.offer(pof.Int64(102))
    await step(peer, "truncate")
    assert await asyncio.wait_for(observed.get(), 5) is QueueLifecycleEvent.TRUNCATED
    assert await other.is_empty()
    assert await other.offer(pof.Int64(42))
    await fresh.destroy()
    assert await asyncio.wait_for(observed.get(), 5) is QueueLifecycleEvent.DESTROYED
    assert fresh.destroyed and other.destroyed
    with pytest.raises(OperationNotSupportedError):
        await first.get_queue("life")
    await step(peer, "provision")
    again: Any = await first.get_queue("life")
    assert await again.poll() == pof.Int64(103)
    print("Verified queue aliases, clear, external truncate, destruction and Java reprovisioning")


async def interrupted(session: Session, peer: Peer, monkeypatch: pytest.MonkeyPatch, *, poll: bool) -> None:
    queue: Any = await session.get_queue("held")
    response = queue._conn._response
    held = asyncio.Event()

    async def barrier() -> None:
        await response()
        held.set()
        await asyncio.Future()

    with monkeypatch.context() as patch:
        patch.setattr(queue._conn, "_response", barrier)
        task = asyncio.create_task(queue.poll() if poll else queue.offer(pof.Int64(77)))
        try:
            await asyncio.wait_for(held.wait(), 5)
            await step(peer, "polled" if poll else "offered")
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError) as cancelled:
                await task
        assert isinstance(cancelled.value.__cause__, WriteOutcomeUnknown)
    assert queue.released
    with pytest.raises(RuntimeError):
        await queue.poll()


async def queue_exchange(port: int, peer: Peer, monkeypatch: pytest.MonkeyPatch, context: pof.PofContext) -> None:
    assert peer.stdout and (await peer.stdout.readline()).strip() == b"QUEUE"
    specs = (
        VerifiedExtendQueue(name="δ-billing", deque=True),
        VerifiedExtendQueue(name="expiry", expiry=True),
        *(
            VerifiedExtendQueue(name=name)
            for name in ("fifo", "life", "held", "bounded", "ordinary", "paged", "records")
        ),
    )
    opts = coherence.Options(
        transport=coherence.Transport.EXTEND,
        ser_format="pof",
        pof_context=context,
        extend=coherence.ExtendOptions(port=port, plaintext=True, verified_queues=specs),
    )
    async with AsyncExitStack() as stack:
        first = await Session.create(opts)
        stack.push_async_callback(first.close)
        second = await Session.create(opts)
        stack.push_async_callback(second.close)
        cache: Any = await first.get_cache("parcels")
        before = first.capabilities
        await ordering(first, peer)
        await expiry(first, peer)
        await lifecycle(first, second, peer)
        for poll in (False, True):
            await interrupted(first, peer, monkeypatch, poll=poll)
        lost: Any = await first.get_queue("held")
        lost._conn._writer.get_extra_info("socket").shutdown(socket.SHUT_RDWR)
        async with asyncio.timeout(5):
            while not lost.released:
                await asyncio.sleep(0.01)
        fresh: Any = await first.get_queue("held")
        assert await fresh.peek() == pof.Int64(78)
        assert await cache.get("written") == "survived"
        assert first.capabilities == before
        await step(peer, "finish", b"QUEUES VERIFIED")
    assert fresh.released
    print("Verified applied queue offer and poll cancellation, no replay, socket loss and cache isolation")
