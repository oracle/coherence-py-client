# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.


"""Offline checks of S4 framing, typed values, cursor bounds and terminal errors."""

import asyncio
import io
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from coherence.event import MapEventType
from tests.conformance.overlap import _gap_writes
from tests.conformance.peer import Peer, dispatch, serve
from tests.conformance.subscription import Evidence, Subscription
from tests.conformance.values import Failure, decode, encode, entries


@pytest.mark.parametrize("balance", ["-9223372036854775808", "0", "42", "9007199254740993", "9223372036854775807"])
def test_long_round_trip(balance: str) -> None:
    values = [
        dict(root="Long", value=balance),
        dict(typeId=10002, version=2, fields=dict(owner="Ada", balance=balance, currency="EUR")),
    ]
    for wire in values:
        assert encode(decode(wire, True), True) == wire


@pytest.mark.parametrize(
    "value",
    [
        dict(root="Long", value=42),
        dict(root="Long", value="01"),
        dict(root="Long", value="9223372036854775808"),
        dict(root="Long", value="-9223372036854775809"),
        dict(root="Integer", value=True),
        dict(root="Integer", value=2**31),
        dict(root="Boolean", value=0),
        dict(root="String", value=None),
        dict(root="Binary", value="1564"),
        dict(root="Integer", value=1, extra=1),
        dict(typeId=10002, version=2, fields=dict(owner="Ada", balance="42")),
    ],
)
def test_reject_lossy_values(value: Any) -> None:
    with pytest.raises(Failure):
        decode(value, True)


def test_sorted_keys_and_native_values() -> None:
    rows = [SimpleNamespace(key=k, value=v) for k, v in [("🥁", False), ("a", None), ("\ue000", 0)]]
    result = entries(rows, False)
    assert [row["key"] for row in result] == ["a", "\ue000", "🥁"]
    assert result[0]["value"] is None and type(result[1]["value"]) is int and result[2]["value"] is False


@pytest.mark.asyncio
async def test_bounded_cursor_and_wakeup() -> None:
    evidence = Evidence()
    assert await evidence.poll(0, 1) == dict(events=[], nextSequence=0)
    asyncio.get_running_loop().call_soon(evidence.append, dict(key="a"))
    first = await evidence.poll(0, 1000)
    assert first == dict(events=[dict(key="a", sequence=1)], nextSequence=1)
    assert await evidence.poll(0, 0) == first
    with pytest.raises(Failure, match="ahead"):
        await evidence.poll(2, 0)
    for _ in range(1024):
        evidence.append(dict(key="b"))
    with pytest.raises(Failure) as exc:
        await evidence.poll(0, 0)
    assert exc.value.code == "CURSOR_EXPIRED"
    assert (await evidence.poll(1, 0))["events"][0]["sequence"] == 2
    evidence.error = ConnectionError("reset")
    with pytest.raises(ConnectionError):
        await evidence.poll(1025, 10)


@pytest.mark.asyncio
async def test_selector_order_and_reset() -> None:
    cache = SimpleNamespace(_events_manager=SimpleNamespace(_generation=1))
    selectors = [dict(id=m, mask=m, predicate=dict(kind="greaterThan", threshold=10), lite=m == 20) for m in (20, 41)]
    args = dict(subscriptionId="s", view=True, filters=selectors)
    subscription = Subscription(cache, args, False)
    cache._events_manager._generation += 1
    subscription.record(41, None)
    with pytest.raises(Failure) as exc:
        await subscription.invoke("events", dict(subscriptionId="s", generation=1, afterSequence=0))
    assert exc.value.code == "INTERRUPTED"
    selectors.reverse()
    with pytest.raises(Failure, match="lite"):
        Subscription(cache, args, False)


def peer() -> Peer:
    return Peer("127.0.0.1:1", "pof-s4-unit", "pof", "writer", near=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("line", [b"\n", b"{", b'{"id":""}', b'{"id":false}', b'{"id":"x","args":NaN}', b"x" * 1048577])
async def test_fatal_input(line: bytes, capsys: pytest.CaptureFixture[str]) -> None:
    with patch("sys.stdin", SimpleNamespace(buffer=io.BytesIO(line))), pytest.raises(ValueError):
        await serve(peer())
    assert not capsys.readouterr().out


@pytest.mark.asyncio
async def test_correlated_errors_then_clean_close(capsys: pytest.CaptureFixture[str]) -> None:
    requests: list[dict[str, Any]] = [
        dict(id="bad", op="hello", args=dict(protocol="v2", contractVersion=1)),
        dict(id="early", op="get", args=dict(key="k")),
        dict(id="deadline", op="close", deadlineMs=True, args={}),
        dict(id="ok", op="close", args={}),
    ]
    wire = "".join(json.dumps(r) + "\n" for r in requests).encode()
    with patch("sys.stdin", SimpleNamespace(buffer=io.BytesIO(wire))):
        assert await serve(peer()) == 0
    answers = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [r["id"] for r in answers] == [r["id"] for r in requests]
    assert [r["error"]["code"] for r in answers[:-1]] == ["UNSUPPORTED", "INVALID_REQUEST", "INVALID_REQUEST"]
    assert answers[-1]["ok"] and answers[-1]["result"] == dict(closed=True)


@pytest.mark.asyncio
async def test_timeout_is_terminal(capsys: pytest.CaptureFixture[str]) -> None:
    instance = peer()
    instance.direct = AsyncMock()

    async def stall(*args: Any) -> None:
        await asyncio.Event().wait()

    instance.direct.put.side_effect = stall
    line = b'{"id":"x","op":"put","deadlineMs":10,"args":{"key":"k","value":null}}\n'
    with patch("sys.stdin", SimpleNamespace(buffer=io.BytesIO(line * 2))), patch.object(instance, "close") as close:
        assert await serve(instance) == 1
    close.assert_awaited_once()
    instance.direct.put.assert_awaited_once()
    result = json.loads(capsys.readouterr().out)
    assert result["id"] == "x" and result["error"]["code"] == "TIMEOUT" and result["error"]["phase"] == "put"


@pytest.mark.asyncio
async def test_invalid_mutation_never_dispatches() -> None:
    instance = peer()
    instance.direct = AsyncMock()
    for preflight in ["true", 0, None]:
        result = await dispatch(
            instance, dict(id="p", op="put", args=dict(key="a", value=None, preflightPresence=preflight))
        )
        assert result["error"]["code"] == "INVALID_REQUEST"
    instance.direct.contains_key.assert_not_called()
    instance.direct.put.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("duplicate", [False, True])
async def test_gap_writes_require_both_callbacks_before_reconnect(duplicate: bool) -> None:
    peer = AsyncMock()
    removed = asyncio.Event()
    deletion = SimpleNamespace(key="b", type=MapEventType.ENTRY_DELETED, old=22, new=None)
    update = SimpleNamespace(key="k", type=MapEventType.ENTRY_UPDATED, old=31, new=15)

    async def remove(key: str) -> None:
        # Deliver the delete first and hold the update past both write responses.
        peer.add_map_listener.await_args.args[0]._emitter.emit("delete", deletion)
        removed.set()

    peer.remove.side_effect = remove
    async with asyncio.timeout(2):
        pending = asyncio.create_task(_gap_writes(peer, int))
        await removed.wait()
        witness = peer.add_map_listener.await_args.args[0]
        assert not pending.done()
        peer.remove_map_listener.assert_not_awaited()
        if duplicate:
            witness._emitter.emit("delete", deletion)
            with pytest.raises(AssertionError):
                await pending
        else:
            witness._emitter.emit("update", update)
            await pending
        peer.remove_map_listener.assert_awaited_once_with(witness)
