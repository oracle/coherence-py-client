# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Public messaging API checks against an independent native Java peer."""

import asyncio
from typing import Any
from uuid import uuid4

from coherence import NamedDeque, NamedQueue, NamedTopic, Options, Session


async def witness(java: Any, op: str, name: str) -> str:
    return await asyncio.to_thread(java.request, f"{op} {name}", "OK")


async def check_queues(session: Session, java: Any) -> None:
    for kind, acquire in (("Queue", session.get_queue), ("PagedQueue", session.get_paged_queue)):
        name = "fifo-" + uuid4().hex
        q: NamedQueue[Any] = await acquire(name)
        assert q is await acquire(name)
        assert q.name == name and q.paged == (kind == "PagedQueue")
        assert await q.is_empty() and await q.size() == 0
        assert await q.peek() is None and await q.poll() is None
        assert await q.offer("first") and await q.offer("second")
        assert await q.peek() == "first" and await q.size() == 2
        assert await witness(java, kind, name) == "fifo"
        assert await q.poll() == "one" and await q.poll() == "two"
        for item in (False, 0, ""):
            assert await q.offer(item)
            actual = await q.poll()
            assert type(actual) is type(item) and actual == item
        assert await q.offer("retained")
        await q.release()
        assert q.released and not q.active
        reopened: NamedQueue[Any] = await acquire(name)
        assert reopened is not q and await reopened.peek() == "retained"
        await reopened.clear()
        assert await reopened.poll() is None
        assert await reopened.offer("discard")
        await reopened.destroy()
        assert reopened.destroyed
        recreated: NamedQueue[Any] = await acquire(name)
        assert await recreated.is_empty()
        sibling: NamedQueue[str] = await session.get_queue("sibling-" + uuid4().hex)
        assert await sibling.offer("sibling")
        peer = await Session.create(Options(address=session.options.address, ser_format=session.format))
        try:
            remote = await (peer.get_queue(name) if kind == "Queue" else peer.get_paged_queue(name))
            assert await remote.offer("remote") and await recreated.peek() == "remote"
            await remote.destroy()
            async with asyncio.timeout(10):
                while not recreated.destroyed:
                    await asyncio.sleep(0.01)
        finally:
            await peer.close()
        replacement: NamedQueue[Any] = await acquire(name)
        assert await replacement.is_empty()
        assert await replacement.offer("fresh")
        assert await replacement.poll() == "fresh"
        assert await sibling.poll() == "sibling"
        await sibling.destroy()
        await replacement.destroy()
        print("verified public", kind, session.format)


async def check_deque(session: Session, java: Any) -> None:
    name = "deque-" + uuid4().hex
    q: NamedDeque[str] = await session.get_deque(name)
    assert q is await session.get_deque(name)
    assert await q.peek_tail() is None and await q.poll_head() is None
    assert await q.offer_tail("right") and await q.offer_head("left")
    assert await q.peek_tail() == "right" and await q.peek_head() == "left"
    assert await witness(java, "Deque", name) == "deque"
    assert await q.poll_tail() == "back" and await q.poll_head() == "front"
    assert await q.poll_tail() is None and await q.peek_head() is None
    peer = await Session.create(Options(address=session.options.address, ser_format=session.format))
    try:
        other: NamedDeque[str] = await peer.get_deque(name)
        assert await q.offer("middle")
        assert await other.offer_head("a")
        assert await q.offer_tail("z")
        assert await other.poll_tail() == "z" and await q.poll() == "a"
        await other.release()
        assert await q.poll_head() == "middle"
        assert await q.offer_head("last")
        again: NamedDeque[str] = await peer.get_deque(name)
        assert await again.peek() == "last"
        await again.destroy()
        async with asyncio.timeout(10):
            while not q.destroyed:
                await asyncio.sleep(0.01)
        fresh: NamedDeque[str] = await session.get_deque(name)
        assert await fresh.is_empty()
        await fresh.destroy()
    finally:
        await peer.close()
    print("verified public Deque", session.format)


async def check_publishers(session: Session, java: Any) -> None:
    name = "publish-" + uuid4().hex
    topic: NamedTopic[str] = await session.get_topic(name)
    assert topic is await session.get_topic(name)
    assert await witness(java, "group", name) == "ready"
    first = await topic.create_publisher()
    second = await topic.create_publisher()
    assert first is not second and first.channel_count > 0
    result = await first.publish_many(["first", "second"])
    assert result.successful and result.channel == 0 and result.accepted_count == 2
    positions = [f"{row.position.page}/{row.position.offset}" for row in result.statuses if row.position]
    assert len(set(positions)) == 2
    assert (await witness(java, "consume", name)).split() == positions
    await first.close()
    await first.close()
    assert first.closed and not second.closed
    assert (await second.publish("sibling", channel=second.channel_count - 1)).successful
    await topic.release()
    assert topic.released and second.closed
    other: NamedTopic[str] = await session.get_topic(name)
    publisher = await other.create_publisher()
    await other.destroy()
    assert other.destroyed and publisher.closed
    fresh: NamedTopic[str] = await session.get_topic(name)
    assert fresh.active and fresh is not other
    await fresh.destroy()
    print("verified public Publisher", session.format)
