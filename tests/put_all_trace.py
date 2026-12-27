# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Single-flight PutAll diagnostic for the S2 fixture. Run one phase per process."""

from __future__ import annotations

import argparse
import asyncio
import json
import platform
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path
from time import perf_counter_ns as now
from typing import Any, Iterator
from unittest.mock import patch
from uuid import uuid4

import grpc

from coherence import Options, Session
from coherence.serialization import proxy
from tests.pof_frames import account_frames
from tests.pof_profile import CALLS, REPEATS, WARMUP, percentiles
from tests.pof_types import NewAccount, new_context


def anchor() -> dict[str, int]:
    start = now()
    return {"start_ns": start, "utc_ns": time.time_ns(), "end_ns": now()}


def stage_times(rows: list[dict[str, Any]], version: int) -> dict[str, list[float]]:
    """Nearest-rank microseconds for each stage, without combining independent percentiles."""
    if not version:
        stages = [("start", "send"), ("send", "reply"), ("reply", "end")]
    else:
        # A Complete can arrive before the write coroutine has resumed.
        # Use the start of the write as the common bound for these two intervals.
        stages = [
            ("start", "write"),
            ("write", "written"),
            ("write", "complete"),
            ("complete", "done"),
            ("done", "set"),
            ("set", "end"),
        ]
    return {
        f"{start}_to_{end}": percentiles([r[end + "_ns"] - r[start + "_ns"] for r in rows]) for start, end in stages
    }


def batches_for(keys: list[str], pair: tuple[Any, Any]) -> list[dict[str, Any]]:
    # Reverse insertion order independently of which value belongs to each key.
    if len(keys) != len(set(keys)) or not all(keys) or not 1 <= len(keys) <= 256:
        raise ValueError("Expected 1–256 unique keys")
    pairs = [{k: pair[(j + phase) % 2] for j, k in enumerate(sorted(keys))} for phase in (0, 1)]
    return [{k: batch[k] for k in keys} for batch in pairs]


class Trace:
    """Observe one cache in a dedicated worker. Wrappers always delegate to the original method."""

    def __init__(self) -> None:
        self.row: dict[str, Any] = {}
        self.lag: list[tuple[int, int]] = []

    def install(self, stack: ExitStack, parent: Any, version: int) -> None:
        if version == 0:
            stub = parent._client_stub
            unary = stub.putAll

            async def put_all(request: Any) -> Any:
                self.row["send_ns"] = now()
                result = await unary(request)
                self.row["reply_ns"] = now()
                return result

            stack.enter_context(patch.object(stub, "putAll", put_all))
            return

        handler = parent._stream_handler
        stream = handler._stream
        stream_type = type(stream)
        write, read = stream_type.write, stream_type.read
        register, send = handler.register_observer, handler.send_proxy_request

        # Single flight lets us restore the observer methods on completion.
        # Also restore them on worker exit if the request is cancelled.
        active = stack.enter_context(ExitStack())

        def observe(observer: Any) -> None:
            register(observer)
            row = self.row
            row.update(id=observer.id, register_ns=now())
            done, signal = observer._done, observer._waiter.set

            def finish() -> None:
                row["done_ns"] = now()
                try:
                    done()
                finally:
                    active.close()

            def wake() -> None:
                signal()
                row["set_ns"] = now()

            active.enter_context(patch.object(observer, "_done", finish))
            active.enter_context(patch.object(observer._waiter, "set", wake))

        async def dispatch(request: Any) -> None:
            assert request.id == self.row["id"]
            self.row["send_ns"] = now()
            await send(request)
            self.row["sent_ns"] = now()

        async def writing(call: Any, request: Any) -> None:
            row = self.row
            tracked = call is stream and request.id == row.get("id")
            if tracked:
                row["write_ns"] = now()
            await write(call, request)
            if tracked:
                row["written_ns"] = now()

        async def reading(call: Any) -> Any:
            response = await read(call)
            received = now()
            if call is stream and response is not grpc.aio.EOF and response.id == self.row.get("id"):
                if response.HasField("message"):
                    self.row["reply_ns"] = received
                elif response.HasField("complete"):
                    self.row["complete_ns"] = received
                    self.row["detected_ns"] = now()
            return response

        stack.enter_context(patch.object(handler, "register_observer", observe))
        stack.enter_context(patch.object(handler, "send_proxy_request", dispatch))
        stack.enter_context(patch.object(stream_type, "write", writing))
        stack.enter_context(patch.object(stream_type, "read", reading))

    @contextmanager
    def heartbeat(self) -> Iterator[None]:
        loop = asyncio.get_running_loop()
        interval = 0.005
        timer: asyncio.TimerHandle

        def schedule() -> None:
            nonlocal timer
            due = loop.time() + interval
            timer = loop.call_at(due, tick, due)

        def tick(due: float) -> None:
            self.lag.append((now(), int((loop.time() - due) * 1e9)))
            schedule()

        schedule()
        try:
            yield
        finally:
            timer.cancel()


def check(row: dict[str, Any], version: int) -> None:
    if version == 0:
        assert row["start_ns"] <= row["send_ns"] <= row["reply_ns"] <= row["end_ns"]
        return
    assert row["id"] > 0
    for order in (
        ("start", "register", "send", "write", "written", "sent", "end"),
        ("write", "complete", "detected", "done", "set", "end"),
    ):
        times = [row[key + "_ns"] for key in order]
        assert times == sorted(times), row
    if "reply_ns" in row:
        assert row["write_ns"] <= row["reply_ns"] <= row["complete_ns"]


async def run(args: argparse.Namespace) -> dict[str, Any]:
    if args.mode == "json":
        proxy("account")(NewAccount)
    options = Options(
        address=args.address,
        ser_format="json" if args.mode == "json" else "pof",
        pof_context=new_context() if args.mode == "typed" else None,
    )
    assert options.address == args.address
    session = await Session.create(options) if args.protocol else Session(options)
    try:
        assert session._protocol_version == args.protocol
        parent = await session.get_cache(args.cache)
        cache = parent.encoded() if args.mode == "encoded" else parent
        frames = account_frames()
        pair = frames if args.mode == "encoded" else (NewAccount("EUR", 42, "Ada"), NewAccount("EUR", 43, "Ada"))
        if args.mode == "typed":
            assert tuple(session._serializer.serialize(v) for v in pair) == tuple(f.data for f in frames)

        keys = args.keys.split(",")
        batches = batches_for(keys, pair)

        async def verify(expected: dict[str, Any]) -> None:
            rows = [e async for e in await cache.get_all(set(expected))]
            assert len(rows) == len(expected) and {e.key: e.value for e in rows} == expected

        seed = {"a": pair[0], "b": pair[1]}
        assert await parent.size() == 0
        await cache.put_all(seed)
        await verify(seed)
        for _ in range(WARMUP):
            assert await cache.put("a", pair[1]) == pair[0]
            assert await cache.get("a") == pair[1]
            await cache.put_all(seed)
            await verify(seed)

        trace = Trace()
        rows: list[dict[str, Any]] = []
        with ExitStack() as stack:
            if args.phase == "trace":
                trace.install(stack, parent, args.protocol)
            for i in range(WARMUP):
                await cache.put_all(batches[1 - i % 2])
            if args.phase == "trace":
                stack.enter_context(trace.heartbeat())
            before = anchor()
            for repeat in range(args.repeats):
                for i in range(args.calls):
                    # 1 seed + mixed warm-up + PutAll warm-up precede the first timed call.
                    ordinal = 2 + 2 * WARMUP + len(rows)
                    row: dict[str, Any] = {"repeat": repeat, "ordinal": ordinal}
                    trace.row = row
                    values = batches[1 - i % 2]
                    cpu = time.process_time_ns()
                    start = now()
                    result = await cache.put_all(values)
                    end = now()
                    used = time.process_time_ns() - cpu
                    assert result is None
                    row.update(start_ns=start, end_ns=end, cpu_ns=used)
                    if args.phase == "trace":
                        check(row, args.protocol)
                    rows.append(row)
            after = anchor()
        if args.phase == "trace" and args.protocol:
            assert len({r["id"] for r in rows}) == len(rows)
        await verify({**seed, **batches[0]})
        stages = stage_times(rows, args.protocol) if args.phase == "trace" else {}
        return dict(
            cache=args.cache,
            protocol=args.protocol,
            mode=args.mode,
            phase=args.phase,
            keys=keys,
            python=platform.python_version(),
            grpc=grpc.__version__,
            platform=platform.platform(),
            before=before,
            after=after,
            warmup=WARMUP,
            calls=args.calls,
            repeats=args.repeats,
            stages_us=stages,
            latency_us=percentiles([r["end_ns"] - r["start_ns"] for r in rows]),
            cpu_us=percentiles([r["cpu_ns"] for r in rows]),
            lag_ns=trace.lag,
            rows=rows,
        )
    finally:
        await session.close()


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("address")
    parser.add_argument("output", type=Path)
    parser.add_argument("--protocol", type=int, choices=(0, 1), required=True)
    parser.add_argument("--phase", choices=("clean", "trace"), required=True)
    parser.add_argument("--mode", choices=("typed", "encoded", "json"), default="typed")
    parser.add_argument("--keys", default="a,b")
    parser.add_argument("--cache", default="pof-" + uuid4().hex)
    parser.add_argument("--calls", type=int, default=CALLS)
    parser.add_argument("--repeats", type=int, default=REPEATS)
    args = parser.parse_args()
    if not __debug__ or not args.cache.startswith("pof-"):
        parser.error("Use assertions and a fresh pof- cache on an isolated S2 fixture")
    if args.calls < 2 or args.calls % 2 or not 1 <= args.repeats <= 20:
        parser.error("Use an even positive call count and 1–20 repeats")
    if args.calls * args.repeats > 100_000 or args.output.exists() or not args.output.parent.is_dir():
        parser.error("Use at most 100,000 calls and a new output path in an existing directory")
    async with asyncio.timeout(180):
        report = await run(args)
    with args.output.open("x") as output:
        json.dump(report, output)
        output.write("\n")
    print(json.dumps({k: v for k, v in report.items() if k not in ("rows", "lag_ns")}))


if __name__ == "__main__":
    asyncio.run(main())
