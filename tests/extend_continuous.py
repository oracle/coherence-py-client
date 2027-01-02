# Copyright (c) 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Independent Java definitions, storage-owner eligibility and lost confirmations."""

import asyncio
import hashlib
import json
import os
import subprocess
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from urllib.parse import unquote, urlparse

import pytest

from coherence import Aggregators as A
from coherence import (
    ExtendOptions,
    Extractors,
    Filters,
    OperationNotSupportedError,
    Options,
    Session,
    Transport,
    WriteOutcomeUnknown,
    pof,
)
from coherence._extend_wire import Rejected
from tests.extend_peer import CORE_SHA256, FIXTURES, free_port, grpc_classpath

LEGACY_SHA = "a74e7c68e78350076a94713cac6751409fb093e4ea03140fd6b73806260a1fc9"


def core(variable: str, expected: str) -> Path:
    if variable not in os.environ:
        pytest.skip(f"Set {variable}")
    jar = Path(os.environ[variable]).resolve(strict=True)
    assert hashlib.sha256(jar.read_bytes()).hexdigest() == expected
    return jar


def options(port: int) -> Options:
    return Options(
        transport=Transport.EXTEND,
        extend=ExtendOptions(port=port, plaintext=True),
        ser_format="pof",
        request_timeout_seconds=10,
    )


async def profile(cache, version: int) -> None:
    predicate = Filters.greater(Extractors.identity(), pof.Int32(40))
    count = cache.continuous_aggregation(A.count(), predicate)
    total = cache.continuous_aggregation(A.long_sum(Extractors.identity()), predicate)
    for definition in (count, total):
        if version < 13:
            for operation in (definition.register, definition.query, definition.remove):
                with pytest.raises(OperationNotSupportedError, match="NamedCache 13"):
                    await operation()
        else:
            await definition.register()
    if version >= 13:
        assert await count.query() == pof.Int32(1) and await total.query() == pof.Int64(43)
        await cache.put("key", pof.Int32(39))
        assert await count.query() == pof.Int32(0) and await total.query() is None
        await cache.put("key", pof.Int32(43))
        assert await total.query() == pof.Int64(43)
        await count.remove()
        await total.remove()
    assert await cache.get("key") == pof.Int32(43)
    print(f"Verified continuous Count/LongSum profile on NamedCache {version}, local refusal={version < 13}")


async def step(peer: asyncio.subprocess.Process, command: str, expected: bytes) -> None:
    assert peer.stdin and peer.stdout
    peer.stdin.write(command.encode() + b"\n")
    await peer.stdin.drain()
    async with asyncio.timeout(15):
        assert (await peer.stdout.readline()).strip() == expected


@asynccontextmanager
async def member(
    tmp_path: Path,
    jar: Path,
    main: str,
    proxy: int,
    cluster: int,
    *,
    storage: bool = True,
    supported: bool = True,
    grpc: int | None = None,
):
    name = f"{main}-{storage}-{supported}"
    cp = os.pathsep.join(map(str, (tmp_path, FIXTURES, jar)))
    if grpc is not None:
        cp += os.pathsep + grpc_classpath(Path(os.environ["EXTEND_GRPC_CLASSPATH"]))
    loaded = tmp_path / f"{name}-classes.log"
    command = [
        "java",
        f"-Xlog:class+load=info:file={loaded}:none",
        "-Xmx256m",
        "-Djava.net.preferIPv4Stack=true",
        "-Dcoherence.localhost=127.0.0.1",
        "-Dcoherence.wka=127.0.0.1",
        f"-Dcoherence.cluster=py-continuous-{os.getpid()}-{cluster}",
        f"-Dcoherence.clusterport={cluster}",
        "-Dcoherence.cacheconfig=readiness.xml",
        "-Dcoherence.serializer=pof",
        f"-Dcoherence.distributed.localstorage={str(storage).lower()}",
        f"-Dproof.port={proxy}",
        f"-Dcoherence.grpc.server.port={grpc or 0}",
        "-Dcoherence.grpc.server.address=127.0.0.1",
        "-cp",
        cp,
        "sample." + main,
        str(supported).lower(),
    ]
    (tmp_path / f"{name}-command.json").write_text(json.dumps(command) + "\n")
    with (tmp_path / f"{name}-stderr.log").open("wb") as errors:
        peer = await asyncio.create_subprocess_exec(
            *command, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=errors
        )
        forced = False
        try:
            async with asyncio.timeout(75):
                assert peer.stdout and (await peer.stdout.readline()).strip() == b"READY"
                yield peer
                assert peer.stdin
                peer.stdin.close()
                await peer.communicate()
                assert peer.returncode == 0
            required = {"com.tangosol.net.CacheFactory"}
            if jar.name == "coherence-26.10.jar":
                required.add("com.tangosol.internal.net.ContinuousAggregationDefinition")
            if main == "ContinuousPeer":
                required.update(
                    {
                        "com.tangosol.coherence.component.net.extend.RemoteNamedCache",
                        "com.tangosol.coherence.component.net.extend.protocol.NamedCacheProtocol",
                        "com.tangosol.coherence.component.net.extend.messageFactory."
                        "NamedCacheFactory$ContinuousAggregationRequest",
                    }
                )
            found = {}
            for line in loaded.read_text().splitlines():
                cls, _, uri = line.partition(" source: ")
                if cls in required:
                    origin = Path(unquote(urlparse(uri).path)).resolve()
                    assert origin == jar
                    found[cls] = str(origin)
            assert set(found) == required
            (tmp_path / f"{name}-origins.json").write_text(json.dumps(found, sort_keys=True) + "\n")
        finally:
            if peer.returncode is None:
                forced = True
                peer.kill()
                await peer.communicate()
            (tmp_path / f"{name}-exit.json").write_text(
                json.dumps({"pid": peer.pid, "exit": peer.returncode, "forced": forced, "core": str(jar)}) + "\n"
            )
            with pytest.raises(ProcessLookupError):
                os.kill(peer.pid, 0)


@pytest.mark.asyncio
async def test_java_remote_and_grpc_definitions(tmp_path: Path) -> None:
    jar = core("EXTEND_COHERENCE_JAR", CORE_SHA256)
    if "EXTEND_GRPC_CLASSPATH" not in os.environ:
        pytest.skip("Set EXTEND_GRPC_CLASSPATH")
    subprocess.run(
        ["javac", "-proc:none", "-cp", jar, "-d", tmp_path, FIXTURES / "ContinuousPeer.java"], check=True, timeout=30
    )
    proxy, cluster, grpc = free_port(), free_port(), free_port()
    assert len({proxy, cluster, grpc}) == 3
    async with member(tmp_path, jar, "ContinuousPeer", proxy, cluster, grpc=grpc) as java, AsyncExitStack() as cleanup:
        native = await Session.create(options(proxy))
        cleanup.push_async_callback(native.close)
        other = await Session.create(options(proxy))
        cleanup.push_async_callback(other.close)
        remote = await Session.create(Options(address=f"127.0.0.1:{grpc}", ser_format="pof", ready_timeout_seconds=5))
        cleanup.push_async_callback(remote.close)
        assert remote.capabilities.grpc_cache_version == 1
        cache, observer, peer = [await s.get_cache("available") for s in (native, other, remote)]
        positive = Filters.greater(Extractors.identity(), pof.Int64(0))
        count = cache.continuous_aggregation(A.count(), positive)
        assert await count.query() == pof.Int32(1)  # Java registered; Python never registers this definition.
        total = peer.continuous_aggregation(A.long_sum(Extractors.identity()), positive)
        await total.register()
        shared = observer.continuous_aggregation(A.long_sum(Extractors.identity()), positive)
        assert await shared.query() == pof.Int64(9007199254740993)
        await shared.register()  # identical definition; no new private ownership
        await peer.put("second", pof.Int64(17))
        await step(java, "sum", b"UPDATED")
        assert await count.query() == pof.Int32(1) and await total.query() == pof.Int64(17)
        independent = observer.continuous_aggregation(A.count())
        with pytest.raises(Rejected):
            await independent.query()
        await independent.register()
        assert await independent.query() == pof.Int32(4)
        await cache.release()
        with pytest.raises(RuntimeError, match="released"):
            await count.query()
        await native.close()
        count = observer.continuous_aggregation(A.count(), positive)
        assert await count.query() == pof.Int32(1) and await shared.query() == pof.Int64(17)
        await step(java, "remove-count", b"REMOVED")
        with pytest.raises(Rejected):
            await count.query()
        assert await independent.query() == pof.Int32(4) and await shared.query() == pof.Int64(17)
        await shared.remove()
        from coherence._messaging import RemoteError

        with pytest.raises(RemoteError):
            await total.query()
        await independent.remove()
        await step(java, "verify", b"VERIFIED")
    print("Verified Java remote/Python gRPC/native shared definitions, independent filters, release and removals")


async def lost_confirmation(proxy: int, observer, *, remove: bool) -> None:
    hold, held = asyncio.Event(), asyncio.Event()
    tasks = set()
    connections = 0

    async def relay(reader, writer):
        nonlocal connections
        connections += 1
        upstream = output = None
        pumps = []

        async def copy(source, target, replies=False):
            while data := await source.read(65536):
                if replies and hold.is_set():
                    held.set()
                    await asyncio.Future()  # owned task, joined on downstream close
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
        task = asyncio.create_task(relay(reader, writer))
        tasks.add(task)

    server = await asyncio.start_server(accept, "127.0.0.1", 0)
    session = None
    try:
        session = await Session.create(options(server.sockets[0].getsockname()[1]))
        cache = await session.get_cache("available")
        definition = cache.continuous_aggregation(A.count())
        shared = observer.continuous_aggregation(A.count())
        if remove:
            await definition.register()
        hold.set()
        pending = asyncio.create_task(definition.remove() if remove else definition.register())
        try:
            async with asyncio.timeout(10):
                await held.wait()
                if remove:
                    with pytest.raises(Rejected):
                        await shared.query()
                else:
                    assert await shared.query() == pof.Int32(1)
                pending.cancel()
                with pytest.raises(asyncio.CancelledError) as failure:
                    await pending
                assert isinstance(failure.value.__cause__, WriteOutcomeUnknown)
                if not remove:
                    await shared.remove()
                assert connections == 1  # no hidden replay or reinstall
        finally:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
    finally:
        if session is not None:
            await session.close()
        server.close()
        await server.wait_closed()
        async with asyncio.timeout(5):
            await asyncio.gather(*tasks)
    print(f"Verified independently applied continuous {'remove' if remove else 'register'}, cancellation and no replay")


@pytest.mark.asyncio
@pytest.mark.parametrize("supported", [False, True])
async def test_actual_storage_owner(tmp_path: Path, supported: bool) -> None:
    jar = core("EXTEND_COHERENCE_JAR", CORE_SHA256)
    storage_jar = jar if supported else core("EXTEND_COHERENCE_V12_JAR", LEGACY_SHA)
    subprocess.run(
        ["javac", "-proc:none", "-cp", jar, "-d", tmp_path, FIXTURES / "ContinuousOwnerPeer.java"],
        check=True,
        timeout=30,
    )
    proxy, cluster = free_port(), free_port()
    assert proxy != cluster
    async with (
        member(tmp_path, storage_jar, "ContinuousOwnerPeer", proxy, cluster, supported=supported) as owner,
        member(tmp_path, jar, "ContinuousOwnerPeer", proxy, cluster, storage=False, supported=supported) as serving,
        AsyncExitStack() as cleanup,
    ):
        session = await Session.create(options(proxy))
        cleanup.push_async_callback(session.close)
        cache = await session.get_cache("available")
        assert session.capabilities.extend_named_cache_version == 13 and await cache.is_ready()
        definition = cache.continuous_aggregation(A.count())
        if supported:
            await definition.register()
            assert await definition.query() == pof.Int32(1)
            await definition.remove()
            await lost_confirmation(proxy, cache, remove=False)
            await lost_confirmation(proxy, cache, remove=True)
        else:
            with pytest.raises(WriteOutcomeUnknown) as failure:
                await definition.register()
            assert isinstance(failure.value.__cause__, Rejected)
        assert await cache.put("owner", pof.Int32(43)) == pof.Int32(42)
        await step(serving, "verify", b"OK")
        await step(owner, "verify", b"OK")
    print(f"Verified ready v13 proxy with independent sole primary owner compatible={supported}")
