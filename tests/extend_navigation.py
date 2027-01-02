# Copyright (c) 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Opt-in published-server qualification, separate from stock heads and refusal controls."""

import asyncio
import hashlib
import json
import os
import subprocess
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import unquote, urlparse

import pytest

from coherence import (
    ExtendOptions,
    OperationNotSupportedError,
    Options,
    Session,
    TopicPosition,
    Transport,
    WriteOutcomeUnknown,
    pof,
)
from tests.extend_continuous import LEGACY_SHA, core, step
from tests.extend_peer import CORE_SHA256, FIXTURES, free_port
from tests.extend_topics import assignment


def profile() -> tuple[Path, str]:
    filename = os.environ.get("EXTEND_SEEK_PROFILE")
    if filename is None:
        pytest.skip("Set EXTEND_SEEK_PROFILE to an independently qualified artifact manifest")
    assert filename is not None
    data = json.loads(Path(filename).read_bytes())
    jar = Path(data["core"]).resolve(strict=True)
    assert hashlib.sha256(jar.read_bytes()).hexdigest() == data["sha"]
    for name, digest in data["grpc"].items():
        assert hashlib.sha256(Path(name).read_bytes()).hexdigest() == digest
    assert data["grpc"][str(jar)] == data["sha"]
    return jar, os.pathsep.join(data["grpc"])


@asynccontextmanager
async def member(tmp: Path, grpc: bool, *, anonymous: bool = False, stock: Path | None = None):
    jar, providers = profile() if stock is None else (stock, str(stock))
    subprocess.run(["javac", "-proc:none", "-cp", jar, "-d", tmp, FIXTURES / "SeekPeer.java"], check=True, timeout=30)
    ports: set[int] = set()
    while len(ports) < 3:
        ports.add(free_port())
    proxy, cluster, rpc = sorted(ports)
    cp = os.pathsep.join(map(str, (tmp, FIXTURES))) + os.pathsep + (providers if grpc else str(jar))
    log = tmp / "classes.log"
    env = dict(os.environ, SEEK_PEER_REPORT=str(tmp / "storage.txt"))
    env.pop("SEEK_PEER_GRPC_PORT", None)
    if grpc:
        env["SEEK_PEER_GRPC_PORT"] = str(rpc)
    command = [
        "java",
        f"-Xlog:class+load=info:file={log}:none",
        "-Xmx384m",
        "-Djava.net.preferIPv4Stack=true",
        "-Dcoherence.localhost=127.0.0.1",
        "-Dcoherence.wka=127.0.0.1",
        f"-Dcoherence.cluster=py-seek-{os.getpid()}-{cluster}",
        f"-Dcoherence.clusterport={cluster}",
        "-Dcoherence.cacheconfig=server.xml",
        "-Dcoherence.pof.config=coherence-pof-config.xml",
        "-Dcoherence.serializer=pof",
        f"-Dproof.port={proxy}",
        "-cp",
        cp,
        "sample.SeekPeer",
    ]
    if anonymous:
        command.append("anonymous")
    (tmp / "command.json").write_text(json.dumps(command) + "\n")
    with (tmp / "java.stderr").open("wb") as errors:
        java = await asyncio.create_subprocess_exec(
            *command, env=env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=errors
        )
        forced = False
        try:
            async with asyncio.timeout(100):
                assert java.stdout and (await java.stdout.readline()).strip() == b"READY"
                yield java, proxy, rpc
                assert java.stdin is not None
                java.stdin.close()
                await java.communicate()
                assert java.returncode == 0
            expected = {"com.tangosol.net.CacheFactory", "com.tangosol.internal.net.topic.impl.paged.PagedTopicCaches"}
            found = {}
            for line in log.read_text().splitlines():
                name, _, uri = line.partition(" source: ")
                if name in expected:
                    assert Path(unquote(urlparse(uri).path)).resolve() == jar
                    found[name] = str(jar)
            assert set(found) == expected
            (tmp / "origins.json").write_text(json.dumps(found) + "\n")
        finally:
            if java.returncode is None:
                forced = True
                java.kill()
                await java.communicate()
            (tmp / "exit.json").write_text(
                json.dumps({"pid": java.pid, "exit": java.returncode, "forced": forced}) + "\n"
            )
            with pytest.raises(ProcessLookupError):
                os.kill(java.pid, 0)


@asynccontextmanager
async def relay(proxy: int):
    hold, held = asyncio.Event(), asyncio.Event()
    tasks = set()

    async def connection(reader, writer):
        upstream = output = None
        pumps = []

        async def copy(source, target, replies=False):
            while data := await source.read(65536):
                if replies and hold.is_set():
                    held.set()
                    await asyncio.Future()
                target.write(data)
                await target.drain()

        try:
            upstream, output = await asyncio.open_connection("127.0.0.1", proxy)
            pumps = [asyncio.create_task(copy(reader, output)), asyncio.create_task(copy(upstream, writer, True))]
            await asyncio.wait(pumps, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in pumps:
                task.cancel()
            await asyncio.gather(*pumps, return_exceptions=True)
            for endpoint in (writer, output):
                if endpoint is not None:
                    endpoint.close()
                    await endpoint.wait_closed()

    def accept(reader, writer):
        tasks.add(asyncio.create_task(connection(reader, writer)))

    server = await asyncio.start_server(accept, "127.0.0.1", 0)
    try:
        yield server.sockets[0].getsockname()[1], hold, held
    finally:
        server.close()
        await server.wait_closed()
        async with asyncio.timeout(5):
            await asyncio.gather(*tasks)


async def exercise(java, session, hold, held, grpc):
    topic = await session.get_topic("navigate")
    sub = await topic.create_subscriber("move", complete_on_empty=True)
    await assignment(sub, 3)

    async def next_row(value):
        (row,) = await sub.receive_wait()
        assert row.channel == 1 and row.value == pof.Int64(value)
        return row

    first = await next_row(1)
    heads = await sub.get_heads([1])
    assert set(heads) == {1}
    second = await next_row(2)
    assert (await sub.commit(first)).successful
    await step(java, "commit", b"OK")
    moved = await sub.seek(1, first.position)
    assert moved.seeked_to == first.position and moved.head == second.position
    with pytest.raises(ValueError):
        await sub.commit(second)
    assert (await next_row(2)).position == second.position
    await step(java, "partial", b"OK")
    for value in (3, 4, 5):
        await next_row(value)
    assert await sub.receive() is None
    moved = await sub.seek(1, heads[1])
    assert moved.seeked_to == heads[1] and moved.head == first.position
    assert 1 not in await sub.get_last_committed()
    assert (await next_row(1)).position == first.position
    fresh_second = await next_row(2)
    assert fresh_second.position == second.position
    await step(java, "rewind", b"OK")
    assert (await sub.commit(fresh_second)).successful
    if not grpc:
        third = await next_row(3)
        assert (await sub.commit(third)).successful
        await step(java, "third", b"OK")
        # Stop replies only after the non-mutating ownership preflight, before
        # dispatching seek. The relay remains opaque to message content.
        original = sub._conn.exchange

        async def gated(op, *args, **kwargs):
            if op == 23:
                hold.set()
            return await original(op, *args, **kwargs)

        sub._conn.exchange = gated
        pending = asyncio.create_task(sub.seek(1, second.position))
        try:
            async with asyncio.timeout(10):
                await held.wait()
                await step(java, "held", b"OK")
                pending.cancel()
                with pytest.raises(asyncio.CancelledError) as caught:
                    await pending
                assert isinstance(caught.value.__cause__, WriteOutcomeUnknown)
                assert sub.closed and not session.closed
        finally:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
            hold.clear()
    await sub.close()
    await step(java, "closed", b"OK")
    await session.close()
    await step(java, "restart", b"VERIFIED")
    label = "gRPC" if grpc else "Extend"
    print(f"Verified {label} partial/drained seek, exact positions, stale receipts and Java restart")


@pytest.mark.asyncio
@pytest.mark.parametrize("grpc", [False, True])
async def test_qualified_simple_seek(tmp_path: Path, grpc: bool) -> None:
    async with member(tmp_path, grpc) as (java, proxy, rpc), relay(proxy) as (port, hold, held):
        options = Options(address=f"127.0.0.1:{rpc}", ser_format="pof", ready_timeout_seconds=5)
        if not grpc:
            options = Options(
                transport=Transport.EXTEND,
                extend=ExtendOptions(port=port, plaintext=True, verified_topic_seek=True),
                ser_format="pof",
                request_timeout_seconds=10,
            )
        session = await Session.create(options)
        try:
            await exercise(java, session, hold, held, grpc)
        finally:
            await session.close()


@pytest.mark.asyncio
async def test_qualified_anonymous_seek(tmp_path: Path) -> None:
    async with member(tmp_path, False, anonymous=True) as (java, proxy, _):
        session = await Session.create(
            Options(
                transport=Transport.EXTEND,
                extend=ExtendOptions(port=proxy, plaintext=True, verified_topic_seek=True),
                ser_format="pof",
                request_timeout_seconds=10,
            )
        )
        try:
            topic = await session.get_topic("navigate")
            sub = await topic.create_subscriber(complete_on_empty=True)
            assert await sub.get_heads() == {}
            await step(java, "publish", b"PUBLISHED")
            (first,) = await sub.receive_wait()
            (second,) = await sub.receive_wait()
            assert (first.value, second.value) == (pof.Int64(1), pof.Int64(2))
            assert set(await sub.get_heads()) == {1}
            assert set(await sub.get_heads([0, 1, 2])) == {1}
            moved = await sub.seek(1, first.position)
            assert moved.seeked_to == first.position and moved.head == second.position
            with pytest.raises(ValueError):
                await sub.commit(second)
            (again,) = await sub.receive_wait()
            assert again == second and (await sub.commit(again)).successful
            await sub.close()
            await session.close()
            await step(java, "verify", b"VERIFIED")
            print("Verified anonymous heads, post-seek delivery and independent durable progress")
        finally:
            await session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "variable,digest", [("EXTEND_COHERENCE_V12_JAR", LEGACY_SHA), ("EXTEND_COHERENCE_JAR", CORE_SHA256)]
)
async def test_stock_heads_and_seek_gate(tmp_path: Path, variable: str, digest: str) -> None:
    jar = core(variable, digest)
    async with member(tmp_path, False, anonymous=True, stock=jar) as (java, proxy, _):
        session = await Session.create(
            Options(transport=Transport.EXTEND, extend=ExtendOptions(port=proxy, plaintext=True), ser_format="pof")
        )
        try:
            topic = await session.get_topic("navigate")
            sub = await topic.create_subscriber(complete_on_empty=True)
            assert await sub.get_heads() == {}
            await step(java, "publish", b"PUBLISHED")
            (first,) = await sub.receive_wait()
            assert first.value == pof.Int64(1)
            assert await sub.get_heads([0, 1, 2]) == {1: TopicPosition(first.position.page, -1)}
            with pytest.raises(OperationNotSupportedError):
                await sub.seek(1, first.position)
            (second,) = await sub.receive_wait()
            assert second.value == pof.Int64(2)
            await sub.close()
            await session.close()
            await step(java, "verify", b"VERIFIED")
            print(f"Verified stock {jar.name} heads, unverified seek refusal and live subscriber")
        finally:
            await session.close()
