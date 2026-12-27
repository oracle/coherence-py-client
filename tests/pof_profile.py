# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Run with python -m tests.pof_profile FIXTURES CLASSPATH_FILE. See docs/pof-profile.rst."""

import argparse
import asyncio
import hashlib
import importlib.util
import json
import math
import os
import platform
import statistics
import subprocess
import sys
import tempfile
import tracemalloc
from pathlib import Path
from time import perf_counter_ns, process_time_ns
from typing import Any, Awaitable, Callable
from uuid import uuid4

import grpc

from coherence import Options, PofFrame, Session
from coherence.serialization import proxy
from tests.pof_frames import account_frames
from tests.pof_types import NewAccount, new_context
from tests.unit.pof_manifest import MANIFEST, load_manifest

WARMUP = 100
REPEATS = 5
CALLS = 200
TRACED = 30
MODES = ("json", "typed", "encoded")
OPS = ("put", "get", "put_all", "get_all")


def percentiles(samples: list[int]) -> list[float]:
    """Nearest-rank p50, p95 and p99 in microseconds."""
    ordered = sorted(samples)
    return [ordered[math.ceil(len(samples) * rank / 100) - 1] / 1000 for rank in (50, 95, 99)]


async def measure(call: Callable[[int], Awaitable[Any]], expected: tuple[Any, Any]) -> dict[str, Any]:
    # Every phase starts with the same seed. Even-length alternating writes restore it.
    for i in range(WARMUP):
        assert await call(i % 2) == expected[i % 2]
    latency: list[int] = []
    rates = []
    cpu = []
    for _ in range(REPEATS):
        elapsed = 0
        used = 0
        for i in range(CALLS):
            index = i % 2
            start_cpu = process_time_ns()
            start = perf_counter_ns()
            result = await call(index)
            duration = perf_counter_ns() - start
            used += process_time_ns() - start_cpu
            assert result == expected[index]
            elapsed += duration
            latency.append(duration)
        rates.append(round(CALLS * 1e9 / elapsed, 1))
        cpu.append(round(used / CALLS / 1000, 2))

    peaks = []
    tracemalloc.start()
    try:
        # Exclude bookkeeping such as the list of peak samples from retained block counts.
        filters = (tracemalloc.Filter(False, __file__), tracemalloc.Filter(False, tracemalloc.__file__))
        before = tracemalloc.take_snapshot().filter_traces(filters)
        for i in range(TRACED):
            tracemalloc.reset_peak()
            baseline = tracemalloc.get_traced_memory()[0]
            result = await call(i % 2)
            peaks.append(tracemalloc.get_traced_memory()[1] - baseline)
            assert result == expected[i % 2]
        after = tracemalloc.take_snapshot().filter_traces(filters)
        retained = sum(stat.count_diff for stat in after.compare_to(before, "lineno"))
    finally:
        tracemalloc.stop()
    return dict(
        rpc_s=rates,
        cpu_us=cpu,
        latency_us=percentiles(latency),
        peak_bytes=statistics.median(peaks),
        net_blocks=retained,
    )


async def worker(port: str, name: str, mode: str, version: int) -> None:
    options = Options(
        address=f"127.0.0.1:{port}",
        ser_format="json" if mode == "json" else "pof",
        pof_context=new_context() if mode == "typed" else None,
    )
    assert options.address == f"127.0.0.1:{port}"
    session = await Session.create(options) if version else Session(options)
    try:
        assert session._protocol_version == version and session.format == ("json" if mode == "json" else "pof")
        parent = await session.get_cache(name)
        cache: Any = parent.encoded() if mode == "encoded" else parent
        serializer = session._serializer
        frames = account_frames()
        if mode == "json":
            proxy("account")(NewAccount)
        accounts = (NewAccount("EUR", 42, "Ada"), NewAccount("EUR", 43, "Ada"))
        a, b = frames if mode == "encoded" else accounts
        values = ({"a": a, "b": b}, {"a": b, "b": a})
        keys = {"a", "b"}

        def prepare() -> bytes:
            if mode == "encoded":
                return PofFrame(frames[0].data).data
            return serializer.serialize(accounts[0])

        payload = prepare()
        if mode != "json":
            assert payload == frames[0].data
        samples = []
        for _ in range(REPEATS * CALLS):
            start = perf_counter_ns()
            data = prepare()
            samples.append(perf_counter_ns() - start)
            assert data == payload

        async def read_all(_: int) -> dict[str, Any]:
            rows = [e async for e in await cache.get_all(keys)]
            if len(rows) != 2:
                raise AssertionError("Expected two entries")
            return {e.key: e.value for e in rows}

        operations: dict[str, tuple[Callable[[int], Awaitable[Any]], tuple[Any, Any]]] = {
            "put": (lambda i: cache.put("a", values[1 - i]["a"]), (a, b)),
            "get": (lambda _: cache.get("a"), (a, a)),
            "put_all": (lambda i: cache.put_all(values[1 - i]), (None, None)),
            "get_all": (read_all, (values[0], values[0])),
        }
        await cache.put_all(values[0])
        # Exercise both directions and both bulk paths before starting the per-cell warm-up.
        for i in range(WARMUP):
            assert await cache.put("a", b) == a
            assert await cache.get("a") == b
            await cache.put_all(values[0])
            assert await read_all(0) == values[0]
        for op in OPS:
            result = await measure(*operations[op])
            assert await read_all(0) == values[0]
            print(
                json.dumps(
                    dict(
                        protocol=version,
                        mode=mode,
                        operation=op,
                        key_bytes=len(serializer.serialize_key("a")),
                        value_bytes=len(payload),
                        prepare_us=percentiles(samples),
                        **result,
                    )
                ),
                flush=True,
            )
    finally:
        await session.close()


def profile(fixtures: Path, classpath: Path) -> None:
    assert load_manifest(fixtures / "pof/manifest.json") == load_manifest()
    deps = classpath.read_text().strip()
    (core,) = [
        path
        for path in map(Path, deps.split(os.pathsep))
        if path.name.startswith("coherence-") and path.name.removeprefix("coherence-")[:1].isdigit()
    ]
    spec = importlib.util.spec_from_file_location("s2", fixtures / "live/run.py")
    assert spec and spec.loader
    s2: Any = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(s2)
    print(
        json.dumps(
            dict(
                core=core.name,
                core_sha256=hashlib.sha256(core.read_bytes()).hexdigest(),
                manifest_sha256=hashlib.sha256(MANIFEST.read_bytes()).hexdigest(),
                python=platform.python_version(),
                grpc=grpc.__version__,
                system=platform.system(),
                machine=platform.machine(),
                warmup=WARMUP,
                repeats=REPEATS,
                calls=CALLS,
                traced=TRACED,
            )
        ),
        flush=True,
    )
    with tempfile.TemporaryDirectory() as temp, s2.cluster(s2.compile_fixture(deps, temp)) as members:
        storage, proxy_member, port = members
        for version in (0, 1):
            for mode in MODES:
                name = "pof-" + uuid4().hex
                for member in (storage, proxy_member):
                    member.request("reset", "OK")
                command = [sys.executable, "-m", "tests.pof_profile", "--worker", port, name, mode, str(version)]
                output = subprocess.check_output(
                    command, timeout=180, text=True, env={**os.environ, "PYTHONHASHSEED": "0"}
                )
                counts = {m.role: m.counts() for m in (storage, proxy_member)}
                assert not any(counts["storage"].values())
                if mode == "json":
                    assert counts["proxy"]["pofRead"] and counts["proxy"]["pofWrite"]
                else:
                    assert not any(counts["proxy"].values())
                for key, balance in (("a", 42), ("b", 43)):
                    assert storage.request(f"observe {name} {key}", "VALUE").lower() == s2.EXPECTED[balance]
                # Session diagnostics also go to stdout. Emit only the four verified result rows.
                rows = [json.loads(line) for line in output.splitlines() if line.startswith("{")]
                assert [row["operation"] for row in rows] == list(OPS)
                for row in rows:
                    print(json.dumps(row), flush=True)


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Correctness checks require Python assertions")
    if sys.argv[1:2] == ["--worker"]:
        asyncio.run(worker(sys.argv[2], sys.argv[3], sys.argv[4], int(sys.argv[5])))
    else:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("fixtures", type=Path)
        parser.add_argument("classpath", type=Path)
        args = parser.parse_args()
        profile(args.fixtures, args.classpath)
