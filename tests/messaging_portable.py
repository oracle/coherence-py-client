# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Native messaging exchanges with Java S2 Account v2 and a Python v1 registration."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from uuid import uuid4

from coherence import NamedQueue, NamedTopic, Options, Session, pof
from tests.messaging_api import witness
from tests.pof_types import Account, old_context

_BALANCE = 2**53 + 1
_SCALARS = (pof.Int32(1), pof.Int64(1), False, "")


def edit(account: Any) -> Account:
    assert isinstance(account, Account)
    assert account == Account("Ada", _BALANCE) and account.data_version == 2
    return account.with_changes(balance=_BALANCE + 1)


async def queues(session: Session, other: Session, java: Any) -> None:
    for kind, acquire in (
        ("Queue", session.get_queue),
        ("PagedQueue", session.get_paged_queue),
        ("Deque", session.get_deque),
    ):
        name = "portable-" + uuid4().hex
        q: NamedQueue[Any] = await acquire(name)
        assert await witness(java, kind + "-send", name) == "checked"
        for expected in _SCALARS:
            actual = await q.poll()
            assert type(actual) is type(expected) and actual == expected
        if kind == "Queue":
            # An unregistered reader cannot materialize a record, even after
            # another session has used the same type ID on this queue.
            missing: NamedQueue[Any] = await other.get_queue(name)
            try:
                await missing.peek()
            except pof.UnsupportedType:
                pass
            else:
                raise AssertionError("Unknown portable type was accepted")
            assert await missing.size() == 1
            await missing.release()
        edited = edit(await q.poll())
        assert await q.poll() is None
        if kind == "Deque":
            deque = await session.get_deque(name)
            for value in reversed((*_SCALARS, edited)):
                assert await deque.offer_head(value)
        else:
            for value in (*_SCALARS, edited):
                assert await q.offer(value)
        assert await witness(java, kind + "-verify", name) == "checked"
        await q.destroy()
        print("verified portable", kind)


async def topics(session: Session, java: Any) -> None:
    name = "portable-" + uuid4().hex
    topic: NamedTopic[Any] = await session.get_topic(name)
    await topic.ensure_subscriber_group("python")
    expected = (await witness(java, "topic-send", name)).split()
    assert len(expected) == 5
    sub = await topic.create_subscriber("python")
    values: list[Any] = []
    for position in expected:
        row = await sub.receive()
        assert row is not None and row.channel == 0
        assert f"{row.position.page}/{row.position.offset}" == position
        if len(values) < len(_SCALARS):
            scalar = _SCALARS[len(values)]
            assert type(row.value) is type(scalar) and row.value == scalar
            values.append(row.value)
        else:
            values.append(edit(row.value))
        assert (await sub.commit(row)).successful
    await sub.close()
    assert await topic.get_remaining_messages("python") == 0
    await topic.destroy_subscriber_group("python")
    target: NamedTopic[Any] = await session.get_topic(name + "-edits")
    await target.ensure_subscriber_group("java")
    publisher = await target.create_publisher()
    ack = await publisher.publish_many(values)
    assert ack.successful
    positions = (await witness(java, "topic-verify", target.name)).split()
    assert len(positions) == len(values)
    for status, actual in zip(ack.statuses, positions):
        assert status.position is not None and f"{status.position.page}/{status.position.offset}" == actual
    assert await target.get_remaining_messages("java") == 0
    await target.destroy()
    await topic.destroy()
    print("verified portable Topic")


@asynccontextmanager
async def opened(options: Options) -> AsyncIterator[Session]:
    session = await Session.create(options)
    try:
        yield session
    finally:
        await session.close()


async def check_portable(java: Any, port: str, expect_topics: bool) -> None:
    address = "127.0.0.1:" + port
    options = Options(address=address, ser_format="pof", pof_context=old_context())
    async with (
        opened(options) as session,
        opened(Options(address=address, ser_format="pof", pof_context=pof.PofContext())) as other,
    ):
        await queues(session, other, java)
        if expect_topics:
            await topics(session, java)
