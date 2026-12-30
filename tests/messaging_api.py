# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Public messaging API checks against an independent native Java peer."""

import asyncio
from typing import Any
from uuid import uuid4

from coherence import (
    NamedDeque,
    NamedQueue,
    NamedTopic,
    Options,
    QueueLifecycleEvent,
    Session,
    Subscriber,
    TopicElement,
    TopicLifecycleEvent,
    pof,
)
from coherence.client import OperationNotSupportedError


async def witness(java: Any, op: str, name: str) -> str:
    return await asyncio.to_thread(java.request, f"{op} {name}", "OK")


async def check_queue_controls(session: Session, expiry: bool) -> None:
    """Exercise all three queue types in parallel so their expiry windows overlap."""

    async def controls(kind: str, acquire: Any) -> None:
        name = "positions-" + uuid4().hex
        queue: NamedQueue[str] = await acquire(name)
        assert await queue.is_ready()
        index = await queue.append("stay")
        assert type(index) is int
        if expiry:
            assert await queue.offer("never", ttl=-1)
            last = await queue.append("expire", ttl=3000)
            assert last is not None and index != last
            if isinstance(queue, NamedDeque):
                first = await queue.prepend("front", ttl=3000)
                assert first is not None and first not in (last, index)
                assert await queue.peek() == "front" and await queue.peek_tail() == "expire"
            assert await queue.size() == (4 if isinstance(queue, NamedDeque) else 3)
            async with asyncio.timeout(15):
                while await queue.size() != 2:
                    await asyncio.sleep(0.1)
        else:
            for insert in [queue.append] + ([queue.prepend] if isinstance(queue, NamedDeque) else []):
                for ttl in (-1, 3000):
                    try:
                        await insert("unsupported", ttl=ttl)
                    except OperationNotSupportedError:
                        continue
                    raise AssertionError("Unsupported expiry request accepted")
            assert await queue.size() == 1
        assert await queue.poll() == "stay"
        if expiry:
            assert await queue.poll() == "never"
        assert await queue.is_empty()
        await queue.destroy()
        print("verified queue controls", kind, session.format, "expiry" if expiry else "unsupported")

    await asyncio.gather(
        controls("Queue", session.get_queue),
        controls("PagedQueue", session.get_paged_queue),
        controls("Deque", session.get_deque),
    )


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
        for item in (False, pof.Int32(0) if session.format == "pof" else 0, ""):
            assert await q.offer(item)
            actual = await q.poll()
            assert type(actual) is type(item) and actual == item
        assert await q.offer("retained")
        released: asyncio.Queue[str] = asyncio.Queue()
        q.on(QueueLifecycleEvent.RELEASED, released.put_nowait)
        await q.release()
        assert await asyncio.wait_for(released.get(), 5) == name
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
        destroyed: asyncio.Queue[str] = asyncio.Queue()
        recreated.on(QueueLifecycleEvent.DESTROYED, destroyed.put_nowait)
        sibling: NamedQueue[str] = await session.get_queue("sibling-" + uuid4().hex)
        assert await sibling.offer("sibling")
        peer = await Session.create(Options(address=session.options.address, ser_format=session.format))
        try:
            remote = await (peer.get_queue(name) if kind == "Queue" else peer.get_paged_queue(name))
            assert await remote.offer("remote") and await recreated.peek() == "remote"
            await remote.destroy()
            assert await asyncio.wait_for(destroyed.get(), 10) == name
            assert recreated.destroyed
        finally:
            await peer.close()
        replacement: NamedQueue[Any] = await acquire(name)
        assert await replacement.is_empty()
        assert await replacement.offer("fresh")
        assert await replacement.poll() == "fresh"
        assert await sibling.poll() == "sibling" and destroyed.empty()
        await sibling.destroy()
        await replacement.destroy()
        print("verified public", kind, session.format)


async def check_deque(session: Session, java: Any) -> None:
    name = "deque-" + uuid4().hex
    q: NamedDeque[str] = await session.get_deque(name)
    assert q is await session.get_deque(name)
    assert await q.peek_tail() is None and await q.poll_head() is None
    right = await q.append("right")
    left = await q.prepend("left")
    assert right is not None and left is not None and right != left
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
        sibling: NamedQueue[str] = await session.get_queue("peer-" + uuid4().hex)
        assert await sibling.offer("safe")
        destroyed: asyncio.Queue[str] = asyncio.Queue()
        q.on(QueueLifecycleEvent.DESTROYED, destroyed.put_nowait)
        await again.destroy()
        assert await asyncio.wait_for(destroyed.get(), 10) == name and q.destroyed
        fresh: NamedDeque[str] = await session.get_deque(name)
        assert await fresh.is_empty()
        assert await fresh.offer_head("new") and await fresh.poll_tail() == "new"
        assert await sibling.poll() == "safe" and destroyed.empty()
        await sibling.destroy()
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


async def delivery(sub: Subscriber[str]) -> TopicElement[str]:
    # An acknowledgement can precede visibility to a non-blocking reader.
    # A transient empty read is the only reason to make another request.
    async with asyncio.timeout(15):
        while (row := await sub.receive()) is None:
            await asyncio.sleep(0.05)
        return row


async def check_topic_controls(session: Session, java: Any) -> None:
    name = "position-" + uuid4().hex
    topic: NamedTopic[str] = await session.get_topic(name)
    count = await topic.get_channel_count()
    assert count > 1
    await topic.ensure_subscriber_group("python")
    worker = await topic.create_subscriber("python", complete_on_empty=True)
    assert await worker.receive() is None
    assert await worker.get_owned_channels() == frozenset(range(count))
    positions = (await witness(java, "publish", name)).split()
    assert len(positions) == 2
    assert await topic.get_remaining_messages("python", [0]) == 2
    assert await topic.get_remaining_messages("python", [1]) == 0
    (first,) = await worker.receive_wait()
    assert first.value == "one" and first.channel == 0
    assert f"{first.position.page}/{first.position.offset}" == positions[0]
    assert 0 in await worker.get_heads([0])
    assert not await worker.is_position_committed(0, first.position)
    assert (await worker.commit(first)).successful
    assert await worker.is_position_committed(0, first.position)
    assert (await worker.get_last_committed())[0] == first.position
    assert await topic.get_remaining_messages("python", [0, 1]) == 1
    assert await witness(java, "remaining", name) == "1"
    (second,) = await worker.receive_wait()
    assert second.value == "two" and second.channel == 0
    assert f"{second.position.page}/{second.position.offset}" == positions[1]
    assert 0 in await worker.get_heads()
    actual = await worker.seek(0, first.position)
    assert actual.channel == 0 and actual.seeked_to == first.position and actual.head == second.position
    assert not await worker.is_position_committed(0, second.position)
    assert await witness(java, "remaining", name) == "1"
    # A seek acknowledgement does not promise immediate delivery. Independently
    # check durable recovery after a lost subscriber and an uncommitted row.
    worker._stream.close()
    assert worker.closed and topic.active
    worker = await topic.create_subscriber("python", complete_on_empty=True)
    (again,) = await worker.receive_wait()
    assert again.channel == 0 and again.position == second.position and again.value == second.value
    assert not await worker.is_position_committed(0, again.position)
    assert (await worker.commit(again)).successful
    assert (await worker.get_last_committed())[0] == again.position
    assert await witness(java, "remaining", name) == "0"
    assert await worker.receive() is None

    destroyed: asyncio.Queue[str] = asyncio.Queue()
    topic.on(TopicLifecycleEvent.DESTROYED, destroyed.put_nowait)
    peer = await Session.create(Options(address=session.options.address, ser_format=session.format))
    try:
        await (await peer.get_topic(name)).destroy()
        assert await asyncio.wait_for(destroyed.get(), 10) == name
        assert topic.destroyed and worker.closed
    finally:
        await peer.close()
    fresh: NamedTopic[str] = await session.get_topic(name)
    assert fresh is not topic and await fresh.get_channel_count() == count
    released: asyncio.Queue[str] = asyncio.Queue()
    fresh.on(TopicLifecycleEvent.RELEASED, released.put_nowait)
    await fresh.release()
    assert await asyncio.wait_for(released.get(), 5) == name
    assert destroyed.empty() and fresh.released
    await (await session.get_topic(name)).destroy()
    print("verified topic controls", session.format)


async def check_subscribers(session: Session, java: Any) -> None:
    name = "subscribe-" + uuid4().hex
    topic: NamedTopic[str] = await session.get_topic(name)
    await topic.ensure_subscriber_group("python")
    assert "python" in await topic.get_subscriber_groups()
    sub = await topic.create_subscriber("python", complete_on_empty=True)
    await sub.heartbeat()
    positions = (await witness(java, "publish", name)).split()
    assert len(positions) == 2
    assert await topic.get_remaining_messages("python") == 2
    for value, expected in zip(("one", "two"), positions):
        row = await delivery(sub)
        assert row.value == value
        assert row.channel == 0
        assert f"{row.position.page}/{row.position.offset}" == expected
        assert row.timestamp.tzinfo is not None
        result = await sub.commit(row)
        assert result.successful and result.position == row.position and result.channel == row.channel
    assert await sub.receive() is None
    assert 0 in await sub.get_owned_channels()
    assert await witness(java, "remaining", name) == "0"
    assert await topic.get_remaining_messages("python") == 0
    await sub.close()
    assert sub.closed and "python" in await topic.get_subscriber_groups()
    await topic.destroy_subscriber_group("python")
    assert "python" not in await topic.get_subscriber_groups()
    await topic.destroy()
    print("verified public Subscriber", session.format)


async def check_recovery(session: Session, java: Any) -> None:
    topic: NamedTopic[str] = await session.get_topic("resume-" + uuid4().hex)
    publisher = await topic.create_publisher()
    group = "workers"
    worker = await topic.create_subscriber(group, complete_on_empty=True)
    published = await publisher.publish_many(["committed", "redeliver"])
    assert published.successful
    first = await delivery(worker)
    assert first.value == "committed"
    assert first.channel == published.channel
    assert first.position == published.statuses[0].position
    assert (await worker.commit(first)).successful
    second = await delivery(worker)
    assert second.value == "redeliver"
    assert second.channel == published.channel
    assert second.position == published.statuses[1].position
    assert await topic.get_remaining_messages(group) == 1
    # Force the loss of only this subscriber's stream.
    worker._stream.close()
    assert worker.closed and not publisher.closed
    resumed = await topic.create_subscriber(group, complete_on_empty=True)
    again = await delivery(resumed)
    assert again.channel == second.channel
    assert again.value == second.value and again.position == second.position
    assert (await resumed.commit(again)).successful
    assert await topic.get_remaining_messages(group) == 0
    assert await resumed.receive() is None
    duplicate = await resumed.commit(again)
    assert duplicate.successful
    await resumed.close()
    waiter = await topic.create_subscriber(group)
    pending = asyncio.create_task(waiter.receive())
    async with asyncio.timeout(3):
        while not waiter._receiving:
            await asyncio.sleep(0)
    await asyncio.sleep(0.15)
    assert not pending.done()
    assert (await publisher.publish("unblock")).successful
    row = await asyncio.wait_for(pending, 10)
    assert row is not None and row.value == "unblock"
    assert (await waiter.commit(row)).successful
    blocked = asyncio.create_task(waiter.receive())
    async with asyncio.timeout(3):
        while not waiter._receiving:
            await asyncio.sleep(0)
    await waiter.close()
    try:
        await blocked
    except ConnectionError:
        pass
    else:
        raise AssertionError("Blocked receive was not interrupted by close")
    assert (await publisher.publish("independent")).successful
    await publisher.close()
    await topic.destroy_subscriber_group(group)
    await topic.destroy()
    print("verified public Recovery", session.format)


async def check_assignment(session: Session, java: Any) -> None:
    topic: NamedTopic[str] = await session.get_topic("assign-" + uuid4().hex)
    publisher = await topic.create_publisher()
    channels = frozenset(range(publisher.channel_count))
    assert len(channels) == await topic.get_channel_count() > 1
    group = "balance"
    left = await topic.create_subscriber(group, complete_on_empty=True)
    # The first receive initializes the subscriber and its channel assignment.
    assert await left.receive() is None
    assert await left.get_owned_channels() == channels
    right = await topic.create_subscriber(group, complete_on_empty=True)
    assert await right.receive() is None
    async with asyncio.timeout(15):
        while True:
            first, second = await asyncio.gather(left.get_owned_channels(), right.get_owned_channels())
            if first and second and not first.intersection(second) and first.union(second) == channels:
                break
            await asyncio.sleep(0.1)
    await right.close()
    async with asyncio.timeout(15):
        while await left.get_owned_channels() != channels:
            await asyncio.sleep(0.1)
    await topic.destroy_subscriber_group(group)
    assert left.closed and not publisher.closed
    await topic.destroy()
    print("verified public Assignment", session.format)


async def check_anonymous(session: Session, java: Any) -> None:
    topic: NamedTopic[str] = await session.get_topic("anon-" + uuid4().hex)
    anonymous = await topic.create_subscriber(complete_on_empty=True)
    publisher = await topic.create_publisher()
    assert await anonymous.receive() is None
    assert not await topic.get_subscriber_groups()
    published = await publisher.publish("broadcast")
    assert published.successful
    event = await delivery(anonymous)
    assert event.value == "broadcast"
    assert event.channel == published.channel
    assert event.position == published.statuses[0].position
    assert await anonymous.receive() is None
    await topic.release()
    assert anonymous.closed and publisher.closed
    fresh: NamedTopic[str] = await session.get_topic(topic.name)
    await fresh.destroy()
    print("verified public Anonymous", session.format)
