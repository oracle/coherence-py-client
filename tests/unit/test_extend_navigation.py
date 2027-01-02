# Copyright (c) 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Simple subscriber navigation retains ownership and exact delivery authority."""

import asyncio
from typing import Any

import pytest

from coherence import OperationNotSupportedError, TopicPosition, WriteOutcomeUnknown
from coherence import _pof as pof
from tests.unit.test_extend_topics import ASSIGNED, DISCONNECTED, OWNED, RECEIVED, response, subscriber


def position(page: int, offset: int) -> pof.UserType:
    return pof.UserType(580, 0, ((0, pof.Int64(page)), (1, pof.Int32(offset))))


def positions(seq: int, values: dict[int, tuple[int, int]]) -> bytes:
    return response(seq, pof.encode_raw({pof.Int32(k): position(*v) for k, v in values.items()}) + b"\x40")


def seeked(seq: int, channel: int = 1) -> bytes:
    pair = pof.UserType(589, 1, ((0, position(213, 1)), (1, position(213, 0))))
    body = pof.encode_raw({pof.Int32(channel): pair}) + b"\x40"
    return response(seq, body).replace(bytes([seq, 3]), bytes([seq, 2, 0x6B, 5]), 1)


def enable(sub: Any) -> None:
    sub._verified_seek = True


@pytest.mark.asyncio
async def test_heads_select_populated_owned_channels(monkeypatch: pytest.MonkeyPatch) -> None:
    session, peer, sub = await subscriber(monkeypatch)
    try:
        assert await sub.get_heads([]) == {}
        peer.replies.extend(
            ((response(5, OWNED),), (positions(6, {0: (-1, -1), 1: (213, 4)}),), (positions(7, {1: (213, -1)}),))
        )
        assert await sub.get_heads() == {1: TopicPosition(213, -1)}
        assert b"\x0a" + pof.encode_raw(pof.Int32Array((1,))) in peer.sent[-1]
        assert not sub.closed
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_seek_gate_and_receipt_revocation(monkeypatch: pytest.MonkeyPatch) -> None:
    session, peer, sub = await subscriber(monkeypatch)
    try:
        with pytest.raises(OperationNotSupportedError):
            await sub.seek(1, TopicPosition(213, 0))
        enable(sub)
        peer.replies.append((response(5, RECEIVED),))
        first, _ = await sub.receive_many(2)
        peer.replies.extend(((response(6, OWNED),), (seeked(7),), (positions(8, {1: (213, 0)}),)))
        result = await sub.seek(1, first.position)
        assert result.seeked_to == first.position
        assert result.head == TopicPosition(213, 1)
        with pytest.raises(ValueError):
            await sub.commit(first)
        assert not sub.closed
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_seek_unverified_watermark_is_uncertain(monkeypatch: pytest.MonkeyPatch) -> None:
    session, peer, sub = await subscriber(monkeypatch)
    try:
        enable(sub)
        peer.replies.extend(((response(5, OWNED),), (seeked(6),), (positions(7, {1: (213, 2)}),)))
        with pytest.raises(WriteOutcomeUnknown) as caught:
            await sub.seek(1, TopicPosition(213, 0))
        assert caught.value.__cause__ is not None
        assert sub.closed
        assert not session.closed
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_seek_queued_cancel_does_not_send(monkeypatch: pytest.MonkeyPatch) -> None:
    session, peer, sub = await subscriber(monkeypatch)
    try:
        enable(sub)
        before = len(peer.sent)
        async with sub._operations:
            task = asyncio.create_task(sub.seek(1, TopicPosition(213, 0)))
            await asyncio.sleep(0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert len(peer.sent) == before
        assert not sub.closed
    finally:
        await session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("after", [False, True])
async def test_assignment_loss_and_return_during_seek(monkeypatch: pytest.MonkeyPatch, after: bool) -> None:
    session, peer, sub = await subscriber(monkeypatch)
    try:
        enable(sub)
        if after:
            peer.replies.extend(((response(5, OWNED),), (seeked(6), DISCONNECTED, ASSIGNED)))
        else:
            peer.replies.append((response(5, OWNED), DISCONNECTED, ASSIGNED))
        with pytest.raises(WriteOutcomeUnknown if after else ValueError):
            await sub.seek(1, TopicPosition(213, 0))
        assert sub.closed == after
        assert len(peer.sent) == (6 if after else 5)
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_cancel_seek_after_dispatch(monkeypatch: pytest.MonkeyPatch) -> None:
    session, peer, sub = await subscriber(monkeypatch)
    try:
        enable(sub)
        peer.replies.append((response(5, OWNED),))
        task = asyncio.create_task(sub.seek(1, TopicPosition(213, 0)))
        async with asyncio.timeout(2):
            while len(peer.sent) < 6:
                await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError) as caught:
            await task
        assert isinstance(caught.value.__cause__, WriteOutcomeUnknown)
        assert sub.closed
        assert not session.closed
    finally:
        await session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["channel", "version", "cardinality", "type", "truncated", "trailing", "format"])
async def test_malformed_seek_confirmation_is_uncertain(monkeypatch: pytest.MonkeyPatch, bad: str) -> None:
    session, peer, sub = await subscriber(monkeypatch)
    try:
        enable(sub)
        frame = seeked(6)
        if bad == "channel":
            frame = seeked(6, 2)
        elif bad == "version":
            frame = frame.replace(b"\x8d\x09\x01", b"\x8d\x09\x00")
        elif bad == "cardinality":
            frame = frame.replace(b"\x5b\x01", b"\x5b\x02")
        elif bad == "type":
            frame = frame.replace(b"\x5b\x01", b"\x55\x01")
        elif bad == "truncated":
            frame = frame[:-1]
        elif bad == "trailing":
            frame += b"\x40"
        else:
            frame = frame.replace(b"\x02\x6b\x05", b"\x03")
        assert frame != seeked(6)
        peer.replies.extend(((response(5, OWNED),), (frame,)))
        with pytest.raises(WriteOutcomeUnknown):
            await sub.seek(1, TopicPosition(213, 0))
        assert sub.closed
    finally:
        await session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("anonymous", [False, True])
async def test_empty_heads_and_anonymous_assignment(monkeypatch: pytest.MonkeyPatch, anonymous: bool) -> None:
    session, peer, sub = await subscriber(monkeypatch)
    try:
        if anonymous:
            sub._group = None
            peer.replies.append((response(5, pof.encode_raw(pof.Int32(3)) + b"\x40", channel=2),))
        else:
            peer.replies.append((response(5, OWNED),))
        peer.replies.append((positions(6, {1: (-1, 0x7FFFFFFF)}),))
        assert await sub.get_heads([1]) == {}
        assert len(peer.sent) == 6
        assert not sub.closed
    finally:
        await session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("values", [{2: (213, -1)}, {1: (213, 0)}, {}, {1: (-1, -1)}])
async def test_heads_reject_invalid_selected_result(monkeypatch: pytest.MonkeyPatch, values: dict) -> None:
    session, peer, sub = await subscriber(monkeypatch)
    try:
        peer.replies.extend(((response(5, OWNED),), (positions(6, {1: (213, 4)}),), (positions(7, values),)))
        with pytest.raises(ValueError):
            await sub.get_heads([1])
        assert sub.closed
    finally:
        await session.close()
