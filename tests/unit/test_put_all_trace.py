# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

import asyncio
from contextlib import ExitStack
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from tests.put_all_trace import Trace, batches_for, check, now, stage_times


def test_batch_order_does_not_change_assignments() -> None:
    reverse = batches_for(["b", "a"], (42, 43))
    assert reverse == batches_for(["a", "b"], (42, 43)) == [{"a": 42, "b": 43}, {"a": 43, "b": 42}]
    assert list(reverse[0]) == ["b", "a"]
    for keys in ([], [""], ["a", "a"], [str(i) for i in range(257)]):
        with pytest.raises(ValueError):
            batches_for(keys, (42, 43))


@pytest.mark.asyncio
async def test_trace_matches_complete_before_write_resumes() -> None:
    trace = Trace()
    signal = asyncio.Event()
    observer = SimpleNamespace(id=17, _waiter=signal, _done=lambda: signal.set())
    reply = SimpleNamespace(id=17, HasField=lambda field: field == "complete")
    other = SimpleNamespace(id=7, HasField=reply.HasField)
    incoming = iter([other, reply])

    class Stream:
        async def read(self) -> Any:
            return next(incoming)

        async def write(self, request: Any) -> None:
            assert await self.read() is other
            assert "complete_ns" not in trace.row
            assert await self.read() is reply
            observer._done()

    original, done = Stream.read, observer._done
    stream = Stream()
    handler = SimpleNamespace(_stream=stream, register_observer=Mock(), send_proxy_request=lambda r: stream.write(r))
    with ExitStack() as stack:
        trace.install(stack, SimpleNamespace(_stream_handler=handler), 1)
        trace.row = {"start_ns": now()}
        handler.register_observer(observer)
        await handler.send_proxy_request(SimpleNamespace(id=17))
        assert signal.is_set()
        assert observer._done is done and "set" not in vars(signal)
        row = trace.row
        row["end_ns"] = now()
        check(row, 1)
        assert row["complete_ns"] <= row["written_ns"]
        assert stage_times([row], 1)["write_to_complete"] == [(row["complete_ns"] - row["write_ns"]) / 1000] * 3
        with pytest.raises(AssertionError):
            check({**row, "complete_ns": row["end_ns"] + 1}, 1)
        del row["complete_ns"]
        with pytest.raises(KeyError):
            check(row, 1)
    assert Stream.read == original


@pytest.mark.asyncio
async def test_unary_trace_preserves_result_failure_and_cancellation() -> None:
    trace = Trace()
    unary = AsyncMock(side_effect=[42, RuntimeError("failed"), asyncio.CancelledError()])
    stub = SimpleNamespace(putAll=unary)
    with ExitStack() as stack:
        trace.install(stack, SimpleNamespace(_client_stub=stub), 0)
        trace.row = {"start_ns": now()}
        assert await stub.putAll(None) == 42
        trace.row["end_ns"] = now()
        check(trace.row, 0)
        assert stage_times([trace.row], 0)["send_to_reply"][0] >= 0
        for error in (RuntimeError, asyncio.CancelledError):
            trace.row = {"start_ns": now()}
            with pytest.raises(error):
                await stub.putAll(None)
            assert "reply_ns" not in trace.row
    assert stub.putAll is unary
