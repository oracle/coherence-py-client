# Copyright (c) 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Pinned stock Java member and the older Python application model shared by the live proofs."""

import asyncio
import hashlib
import os
import socket
import subprocess
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from urllib.parse import unquote, urlparse

import coherence
from coherence import ExtendOptions, NamedCache, Options, Session, Transport, WriteOutcomeUnknown, pof
from coherence.pof import PortableField

FIXTURES = Path(__file__).parent / "fixtures" / "extend"
CORE_SHA256 = "1c973969ab3a469d4aa9d7a4d9a1d6841fb2063ff8766252160f19df6f6fa4cf"


@dataclass(frozen=True)
class Key:
    tenant: str | None
    number: int


class Associated(Key, coherence.KeyAssociation):
    def get_associated_key(self) -> str | None:
        return self.tenant


def write_key(writer: pof.PofWriter, key: Key) -> None:
    writer.write_string(0, key.tenant)
    writer.write_int64(1, key.number)


@dataclass(frozen=True)
class Asset(pof.Evolvable):
    number: int
    name: str | None


@dataclass(frozen=True)
class Parcel(Asset):
    insured: bool
    weight: int


def old_model() -> pof.PofContext:
    context = pof.PofContext()
    context.register(10004, Associated, read=lambda r: Associated(r.read_string(0), r.read_int64(1)), write=write_key)
    context.register(10001, Key, read=lambda r: Key(r.read_string(0), r.read_int64(1)), write=write_key)
    context.register_portable(
        8101, Asset, version=1, fields=[PortableField(0, "number", pof.Int64), PortableField(1, "name", str)]
    )
    context.register_portable(
        8103, Parcel, version=2, fields=[PortableField(0, "insured", bool), PortableField(1, "weight", pof.Int32)]
    )
    return context


def free_port(exclude: int = 0) -> int:
    for _ in range(10):
        with socket.socket() as tcp, socket.socket(type=socket.SOCK_DGRAM) as udp:
            tcp.bind(("127.0.0.1", 0))
            address = tcp.getsockname()
            try:
                udp.bind(address)
            except OSError:
                continue
            port = int(address[1])
            # Java cannot use base 65535 for its multiplexed cluster subports.
            if port != exclude and port < 65535:
                return port
    raise RuntimeError("No available loopback port for the Extend proof")


def compile_peer(tmp_path: Path) -> None:
    jar = Path(os.environ["EXTEND_COHERENCE_JAR"]).resolve(strict=True)
    if hashlib.sha256(jar.read_bytes()).hexdigest() != CORE_SHA256:
        raise ValueError("Expected the stock Coherence CE 26.10 core JAR")
    subprocess.run(
        ["javac", "-proc:none", "-encoding", "UTF-8", "-cp", jar, "-d", tmp_path, *sorted(FIXTURES.glob("*.java"))],
        check=True,
        timeout=30,
    )
    subprocess.run(
        ["java", "-cp", jar, "com.tangosol.io.pof.generator.PortableTypeGenerator", tmp_path], check=True, timeout=30
    )


def grpc_classpath(path: Path) -> str:
    files = [Path(f).resolve(strict=True) for f in path.read_text().strip().split(os.pathsep)]
    expected = (FIXTURES / "ce26.10.sha256").read_text().splitlines()
    actual = [f"{hashlib.sha256(f.read_bytes()).hexdigest()}  {f.name}" for f in files]
    if sorted(actual) != sorted(expected):
        raise ValueError("Unexpected CE 26.10 gRPC classpath")
    return os.pathsep.join(map(str, files))


def verify_origins(log: Path, classpath: str, version: int) -> None:
    # Check the providers actually loaded, as well as the files available to the JVM.
    classes, _, core, *jars = map(Path, classpath.split(os.pathsep))
    providers = {path.name: path for path in jars}
    route = "cache.NamedCacheProxyProtocol" if version else "v0.NamedCacheService"
    expected = {
        "sample.Parcel": classes,
        "com.tangosol.io.pof.ConfigurablePofContext": core,
        "com.tangosol.coherence.component.net.extend.messageFactory.NamedCacheFactory": core,
        "com.oracle.coherence.io.json.JsonSerializer": providers["coherence-json-26.10.jar"],
        "com.oracle.coherence.grpc.proxy.NettyNamedCacheService": providers["coherence-grpc-proxy-26.10.jar"],
        f"com.oracle.coherence.grpc.proxy.common.{route}": providers["coherence-grpc-proxy-common-26.10.jar"],
    }
    seen = set()
    with log.open() as lines:
        for line in lines:
            name, _, source = line.strip().partition(" source: ")
            if name in expected:
                uri = urlparse(source)
                assert uri.scheme == "file" and Path(unquote(uri.path)).resolve() == expected[name].resolve(), line
                seen.add(name)
    assert seen == expected.keys(), expected.keys() - seen
    print(f"Verified {len(seen)} class origins for CE 26.10 gRPC v{version} and Extend")


@asynccontextmanager
async def member(
    tmp_path: Path,
    mixed_version: int | None = None,
    *,
    readiness_jar: Path | None = None,
    trace_jars: str | None = None,
    membership: bool = False,
) -> AsyncIterator[tuple[asyncio.subprocess.Process, int, int | None]]:
    jar = readiness_jar or Path(os.environ["EXTEND_COHERENCE_JAR"]).resolve(strict=True)
    proxy = free_port()
    cluster = free_port(proxy)
    classpath = os.pathsep.join(map(str, [tmp_path, FIXTURES, jar]))
    main = "sample.ReadyPeer" if readiness_jar else "sample.Peer"
    if membership:
        main = "sample.MembershipPeer"
    if trace_jars:
        classpath += os.pathsep + trace_jars
        main = "sample.TracePeer"
    grpc = None
    if readiness_jar is None and (extra := os.environ.get("EXTEND_GRPC_CLASSPATH")):
        classpath += os.pathsep + grpc_classpath(Path(extra))
        grpc = free_port(proxy)
        while grpc == cluster:
            grpc = free_port(proxy)
    if mixed_version is not None and grpc is None:
        raise ValueError("Mixed consumers require EXTEND_GRPC_CLASSPATH")
    log = tmp_path / f"loaded-{mixed_version}.log"
    logging = [f"-Xlog:class+load=info:file={log}:none"] if mixed_version is not None else []
    peer = await asyncio.create_subprocess_exec(
        "java",
        *logging,
        "-Xmx384m",
        "-Djava.net.preferIPv4Stack=true",
        "-Dcoherence.localhost=127.0.0.1",
        "-Dcoherence.wka=127.0.0.1",
        f"-Dcoherence.cluster=py-extend-{os.getpid()}-{proxy}",
        f"-Dcoherence.clusterport={cluster}",
        "-Dcoherence.cacheconfig=readiness.xml" if readiness_jar else "-Dcoherence.cacheconfig=server.xml",
        "-Dcoherence.pof.config=coherence-pof-config.xml" if readiness_jar else "-Dcoherence.pof.config=pof.xml",
        "-Dcoherence.serializer=pof",
        f"-Dproof.port={proxy}",
        f"-Dproof.mixed={str(mixed_version is not None).lower()}",
        f"-Dcom.oracle.coherence.grpc.services.proxy.v1.ProxyServiceGrpc.enabled={str(mixed_version != 0).lower()}",
        f"-Dproof.grpc={str(grpc is not None).lower()}",
        f"-Dcoherence.grpc.server.port={grpc or 0}",
        "-Dcoherence.grpc.server.address=127.0.0.1",
        "-cp",
        classpath,
        main,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
    )
    try:
        async with asyncio.timeout(90):
            assert peer.stdout and (await peer.stdout.readline()).strip() == b"READY"
            yield peer, proxy, grpc
            command = b"verify\n" if readiness_jar else b"updated\n"
            out, _ = await peer.communicate(None if trace_jars else command)
            assert peer.returncode == 0 and out.strip() == b"VERIFIED"
            if mixed_version is not None:
                verify_origins(log, classpath, mixed_version)
    finally:
        if peer.returncode is None:
            peer.kill()
            await peer.communicate()


async def lost_confirmation(direct: ExtendOptions, observer: NamedCache[str, pof.Int32], *, scope: str) -> None:
    """Hold proxy replies after ensure. Only the independent reader can see the committed write."""
    hold = asyncio.Event()
    held = asyncio.Event()
    connections = 0

    async def pump(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, *, replies: bool) -> None:
        while data := await reader.read(65536):
            if replies and hold.is_set():
                held.set()
                # Drop this response when the cancelled client closes its connection.
                return
            writer.write(data)
            await writer.drain()

    async def relay(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal connections
        connections += 1
        try:
            upstream, proxy = await asyncio.open_connection(direct.host, direct.port)
            try:
                async with asyncio.TaskGroup() as pipes:
                    replies = pipes.create_task(pump(upstream, writer, replies=True))
                    await pump(reader, proxy, replies=False)
                    replies.cancel()
            finally:
                proxy.transport.abort()
        finally:
            writer.transport.abort()

    async with asyncio.timeout(25), asyncio.TaskGroup() as clients:

        def accepted(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            clients.create_task(relay(reader, writer))

        async with await asyncio.start_server(accepted, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            session = await Session.create(
                Options(transport=Transport.EXTEND, extend=replace(direct, port=port), scope=scope, ser_format="pof")
            )
            try:
                handle: NamedCache[str, pof.Int32] = await session.get_cache("routes")
                hold.set()
                write = asyncio.create_task(handle.put("lost", pof.Int32(77)))
                try:
                    await held.wait()
                    assert await observer.get("lost") == pof.Int32(77)
                    assert not write.done()
                finally:
                    write.cancel()
                    try:
                        await write
                    except asyncio.CancelledError as cancelled:
                        assert isinstance(cancelled.__cause__, WriteOutcomeUnknown)
                    else:
                        raise AssertionError("Expected cancellation of the unconfirmed write")
                assert not session.is_ready()
                assert connections == 1
                hold.clear()
                assert await observer.put("lost", pof.Int32(78)) == pof.Int32(77)
                assert await handle.get("lost") == pof.Int32(78)
                assert connections == 2
            finally:
                await session.close()
    print("Verified uncertain Extend write by independent readback and recovery without replay")


async def relay_connection(reader, writer, proxy: int, hold: asyncio.Event, held: asyncio.Event):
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
