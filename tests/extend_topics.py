# Copyright (c) 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Public native Topics operations against the stock Java peer in extend_proof."""

import asyncio
import socket
from typing import Any

import pytest

from coherence import (
    NamedTopic,
    OperationNotSupportedError,
    Session,
    Subscriber,
    TopicLifecycleEvent,
    TopicPosition,
    WriteOutcomeUnknown,
    _extend_wire,
    pof,
)


async def assignment(sub: Subscriber[Any], count: int) -> frozenset[int]:
    async with asyncio.timeout(10):
        while True:
            owned = await sub.get_owned_channels()
            if len(owned) == count:
                return owned
            await asyncio.sleep(0.025)


async def from_java(session: Session) -> None:
    topic: NamedTopic[Any] = await session.get_topic("from-java")
    assert topic is await session.get_topic("from-java")
    assert session.capabilities.extend_named_topic_version == session.capabilities.extend_topic_service_version == 1
    first = await topic.create_subscriber("python")
    (row,) = await first.receive_wait()
    assert row.channel == 1
    assert row.value == pof.Int64(9007199254740997)
    assert row.timestamp.tzinfo is not None
    assert await first.get_heads([1]) == {1: TopicPosition(row.position.page, -1)}
    assert await first.get_heads([]) == {}
    with pytest.raises(OperationNotSupportedError, match="verified_topic_seek"):
        await first.seek(1, row.position)
    assert not first.closed
    print("Verified stock subscriber heads and explicit seek deployment gate")
    # Lose the actual TCP connection with one outstanding position.
    channel: Any = first
    channel._conn._writer.get_extra_info("socket").shutdown(socket.SHUT_RDWR)
    async with asyncio.timeout(5):
        while not first.closed:
            await asyncio.sleep(0.01)
    assert await topic.get_remaining_messages("python", [1]) == 1
    retry = await topic.create_subscriber("python")
    (again,) = await retry.receive_wait()
    assert again == row
    with pytest.raises(ValueError):
        await retry.commit(row)
    result = await retry.commit(again)
    assert result.successful
    assert (result.channel, result.position) == (row.channel, row.position)
    assert await retry.is_position_committed(1, row.position)
    assert (await retry.get_last_committed())[1] == row.position
    await retry.heartbeat()
    await retry.close()
    fresh = await topic.create_subscriber("python", complete_on_empty=True)
    assert await fresh.receive() is None
    await topic.release()
    assert fresh.closed
    assert topic.released
    print("Verified Java to Python POF Long, socket loss, exact redelivery, commit and empty restart")


async def to_java(session: Session) -> None:
    topic: NamedTopic[Any] = await session.get_topic("from-python")
    assert await topic.get_channel_count() == 3
    await topic.ensure_subscriber_group("copy")
    assert await topic.get_subscriber_groups() == {"java", "copy"}
    pub = await topic.create_publisher(channel=1)
    assert pub.channel_count == 3
    assert pub.max_batch_size > 0
    values = (pof.Int64(9007199254740993), pof.Int64(9007199254740995))
    published = await pub.publish_many(values)
    assert published.successful
    assert published.accepted_count == 2
    await pub.close()
    sub = await topic.create_subscriber("copy")
    received = list(await sub.receive_wait(2))
    if len(received) == 1:
        received.extend(await sub.receive_wait())
    assert tuple(row.value for row in received) == values
    assert [(r.channel, r.position) for r in received] == [(1, s.position) for s in published.statuses]
    assert await topic.get_remaining_messages("copy") == 2
    assert (await sub.commit(received[-1])).successful
    await topic.destroy_subscriber_group("copy")
    assert sub.closed
    assert await topic.get_subscriber_groups() == {"java"}
    await topic.release()
    print("Verified ordered Python to Java batch, position match and independent durable groups")


async def lifecycle(first: Session, second: Session) -> None:
    temp: NamedTopic[Any] = await first.get_topic("ephemeral")
    remote: NamedTopic[Any] = await second.get_topic("ephemeral")
    destroyed = asyncio.Event()
    remote.on(TopicLifecycleEvent.DESTROYED, lambda name: destroyed.set())
    sub = await temp.create_subscriber(complete_on_empty=True)
    assert await sub.receive() is None
    assert await sub.get_heads() == {}
    publisher = await temp.create_publisher()
    status = await publisher.publish(pof.Int64(9007199254740999))
    (row,) = await sub.receive_wait()
    assert row.position == status.statuses[0].position
    assert row.value == pof.Int64(9007199254740999)
    assert (await sub.commit(row)).successful
    await temp.destroy()
    await asyncio.wait_for(destroyed.wait(), 5)
    assert temp.destroyed
    assert remote.destroyed
    assert sub.closed
    assert publisher.closed
    print("Verified anonymous subscriber and cross-session topic destruction")


async def reassign(first: Session, second: Session) -> None:
    topic: NamedTopic[Any] = await first.get_topic("transfer")
    other: NamedTopic[Any] = await second.get_topic("transfer")
    await topic.ensure_subscriber_group("workers")
    owner = await topic.create_subscriber("workers")
    channels = await assignment(owner, 3)
    publisher = await topic.create_publisher()
    rows = {}
    # Use automatic allocation. Whichever channel moves, the first
    # subscriber will have an outstanding delivery on it.
    for ch in sorted(channels):
        status = await publisher.publish(pof.Int64(42 + ch), channel=ch)
        (row,) = await owner.receive_wait()
        assert row.channel == ch
        assert row.position == status.statuses[0].position
        rows[ch] = row
    replacement = await other.create_subscriber("workers")
    async with asyncio.timeout(10):
        while True:
            moved = await replacement.get_owned_channels()
            if moved and await owner.get_owned_channels() == channels - moved:
                break
            await asyncio.sleep(0.025)
    for _ in moved:
        (again,) = await replacement.receive_wait()
        assert again.channel in moved
        assert again == rows[again.channel]
        with pytest.raises(ValueError):
            await owner.commit(rows[again.channel])
        assert (await replacement.commit(again)).successful
    await replacement.close()
    assert await assignment(owner, 3) == channels
    for ch in moved:
        with pytest.raises(ValueError):
            await owner.commit(rows[ch])
    await topic.destroy_subscriber_group("workers")
    await topic.release()
    await other.release()
    print("Verified native channel transfer, exact redelivery and stale commit rejection after reassignment")


async def interrupted(first: Session, second: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    topic: NamedTopic[Any] = await first.get_topic("held")
    observer: NamedTopic[Any] = await second.get_topic("held")
    await observer.ensure_subscriber_group("reader")
    publisher: Any = await topic.create_publisher()
    read = publisher._conn._response
    held = asyncio.Event()

    async def barrier() -> _extend_wire.Response:
        response: _extend_wire.Response = await read()
        held.set()
        await asyncio.Event().wait()
        return response

    # Withhold the actual reply before decoding it. The other session
    # independently confirms that the publish has taken effect.
    with monkeypatch.context() as patch:
        patch.setattr(publisher._conn, "_response", barrier)
        pending = asyncio.create_task(publisher.publish(pof.Int64(71)))
        try:
            await asyncio.wait_for(held.wait(), 5)
            assert await observer.get_remaining_messages("reader") == 1
            assert not pending.done()
        finally:
            pending.cancel()
            with pytest.raises(asyncio.CancelledError) as error:
                await pending
        assert isinstance(error.value.__cause__, WriteOutcomeUnknown)
    assert publisher.closed
    assert observer.active
    successor = await topic.create_publisher()
    result = await successor.publish(pof.Int64(72))
    assert result.successful
    # An uncommitted position can be redelivered on a connector reset.
    # Count distinct server positions instead of counting receive calls.
    assert await observer.get_remaining_messages("reader") == 2
    fresh = await observer.create_subscriber("reader", complete_on_empty=True)
    (row,) = await fresh.receive_wait()
    assert row.value == pof.Int64(71)
    assert row.channel == 0
    assert (await fresh.commit(row)).successful
    (next_row,) = await fresh.receive_wait()
    assert next_row.position == result.statuses[0].position
    assert next_row.value == pof.Int64(72)
    assert (await fresh.commit(next_row)).successful
    assert await observer.get_remaining_messages("reader") == 0
    assert await fresh.receive() is None
    await topic.release()
    await observer.release()
    assert successor.closed
    assert fresh.closed
    print("Verified applied publish cancellation, uncertainty, retained count and no replay")


async def topic_exchange(first: Session, second: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    before = first.capabilities
    assert before.extend_named_topic_version is None
    await from_java(first)
    await to_java(first)
    await lifecycle(first, second)
    await reassign(first, second)
    await interrupted(first, second, monkeypatch)
    cache: Any = await first.get_cache("parcels")
    assert await cache.get("written") == "survived"
    assert first.capabilities == before
