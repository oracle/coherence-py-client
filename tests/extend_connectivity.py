# Copyright (c) 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Stock CE 26.10 direct and discovered mTLS connections to two real proxy members."""

import asyncio
import hashlib
import os
import signal
import ssl
import subprocess
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import replace
from pathlib import Path
from typing import AsyncIterator

import pytest

from coherence import ExtendOptions, ExtendTLS, NamedCache, Options, Session, Transport, WriteOutcomeUnknown, pof
from coherence._extend_wire import ProtocolError, Rejected
from coherence.event import MapListener, SessionLifecycleEvent
from coherence.filter import Filters
from tests.extend_proof import CORE_SHA256, FIXTURES, free_port

Member = asyncio.subprocess.Process


def prepare(directory: Path, jar: Path) -> ExtendTLS:
    def run(*cmd: str) -> None:
        subprocess.run(cmd, check=True, cwd=directory, timeout=30)

    run("javac", "-proc:none", "-cp", str(jar), "-d", ".", str(FIXTURES / "Routing.java"))
    run(
        "keytool",
        "-genkeypair",
        "-alias",
        "server",
        "-keyalg",
        "EC",
        "-dname",
        "CN=extend.test",
        "-ext",
        "SAN=dns:extend.test,dns:localhost",
        "-storetype",
        "PKCS12",
        "-keystore",
        "server.p12",
        "-storepass",
        "test-only",
    )
    run(
        "keytool",
        "-exportcert",
        "-alias",
        "server",
        "-keystore",
        "server.p12",
        "-storepass",
        "test-only",
        "-rfc",
        "-file",
        "server.pem",
    )
    run(
        "openssl",
        "req",
        "-x509",
        "-newkey",
        "ec",
        "-pkeyopt",
        "ec_paramgen_curve:prime256v1",
        "-nodes",
        "-subj",
        "/CN=127.0.0.1",
        "-days",
        "1",
        "-addext",
        "subjectAltName=IP:127.0.0.1",
        "-addext",
        "extendedKeyUsage=clientAuth",
        "-keyout",
        "client.key",
        "-out",
        "client.pem",
    )
    run(
        "keytool",
        "-importcert",
        "-noprompt",
        "-alias",
        "client",
        "-keystore",
        "trust.p12",
        "-storetype",
        "PKCS12",
        "-storepass",
        "test-only",
        "-file",
        "client.pem",
    )
    return ExtendTLS(
        server_name="extend.test",
        ca_file=str(directory / "server.pem"),
        cert_file=str(directory / "client.pem"),
        key_file=str(directory / "client.key"),
    )


@asynccontextmanager
async def member(
    directory: Path, jar: Path, cluster: str, ns: int, port: int, *, storage: bool, abrupt: bool = False
) -> AsyncIterator[Member]:
    java = await asyncio.create_subprocess_exec(
        "java",
        "-Xmx256m",
        "-Djava.net.preferIPv4Stack=true",
        "-Dcoherence.localhost=127.0.0.1",
        "-Dcoherence.wka=127.0.0.1",
        f"-Dcoherence.cluster={cluster}",
        f"-Dcoherence.clusterport={ns}",
        "-Dcoherence.cacheconfig=routing.xml",
        "-Dcoherence.serializer=pof",
        f"-Dcoherence.distributed.localstorage={str(storage).lower()}",
        f"-Dproof.port={port}",
        "-cp",
        os.pathsep.join((str(directory), str(FIXTURES), str(jar))),
        "sample.Routing",
        cwd=directory,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
    )
    try:
        assert java.stdout and (await java.stdout.readline()).strip() == b"READY"
        yield java
        assert java.returncode is None
        if abrupt:
            java.kill()
        # Python 3.11 only closes stdin when communicate gets explicit input.
        async with asyncio.timeout(25):
            await java.communicate(b"")
        assert java.returncode == (-signal.SIGKILL if abrupt else 0)
        print(f"Verified Extend proxy {port} exit {java.returncode}")
    finally:
        if java.returncode is None:
            java.kill()
            await java.communicate()


async def command(java: Member, text: str) -> None:
    assert java.stdin and java.stdout
    java.stdin.write((text + "\n").encode())
    await java.stdin.drain()
    assert (await java.stdout.readline()).strip() == b"OK"


def options(endpoint: ExtendOptions) -> Options:
    return Options(transport=Transport.EXTEND, extend=endpoint, scope="tenant", ser_format="pof")


async def check_refusals(directory: Path, discovered: ExtendOptions, tls: ExtendTLS) -> None:
    subject = (directory / "subject.pof").read_bytes()
    missing = options(replace(discovered, proxy_service="Missing"))
    with pytest.raises(LookupError):
        await Session.create(missing)
    for invalid in (replace(tls, server_name="wrong.test"), replace(tls, ca_file=str(directory / "client.pem"))):
        invalid_tls = options(replace(discovered, tls=invalid))
        with pytest.raises(ssl.SSLCertVerificationError):
            await Session.create(invalid_tls)
    no_client = replace(tls, cert_file=None, key_file=None)
    missing_cert = options(replace(discovered, tls=no_client))
    with pytest.raises((OSError, asyncio.IncompleteReadError)):
        await Session.create(missing_cert)
    wrong_cluster = options(replace(discovered, cluster="wrong-cluster"))
    with pytest.raises((Rejected, ConnectionError, asyncio.IncompleteReadError)):
        await Session.create(wrong_cluster)
    unsupported_identity = options(replace(discovered, identity_token=subject))
    with pytest.raises((Rejected, ConnectionError, asyncio.IncompleteReadError, ProtocolError)):
        await Session.create(unsupported_identity)
    print("Verified Extend refusals for missing service, trust, name, client certificate, cluster and Subject")


def assert_route(session: Session, port: int, generation: int) -> None:
    profile = session.capabilities
    assert session.is_ready()
    assert profile.extend_generation == generation
    assert profile.extend_endpoint == f"127.0.0.1:{port}"
    assert profile.supports("lookup")


async def lost_confirmation(direct: ExtendOptions, observer: NamedCache[str, pof.Int32]) -> None:
    """Hold encrypted replies after ensure. Only the independent reader can see the committed write."""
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
            session = await Session.create(options(replace(direct, port=port)))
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
                    with pytest.raises(asyncio.CancelledError) as cancelled:
                        await write
                assert isinstance(cancelled.value.__cause__, WriteOutcomeUnknown)
                assert not session.is_ready()
                assert connections == 1
                hold.clear()
                assert await observer.put("lost", pof.Int32(78)) == pof.Int32(77)
                assert await handle.get("lost") == pof.Int32(78)
                assert connections == 2
            finally:
                await session.close()
    print("Verified uncertain Extend write by independent readback and recovery without replay")


@pytest.mark.asyncio
async def test_java_connectivity(tmp_path: Path) -> None:
    jar = Path(os.environ["EXTEND_COHERENCE_JAR"]).resolve(strict=True)
    assert hashlib.sha256(jar.read_bytes()).hexdigest() == CORE_SHA256
    tls = prepare(tmp_path, jar)
    ns = free_port()
    a = free_port(ns)
    cluster = f"py-routes-{os.getpid()}-{ns}"
    direct = ExtendOptions(port=a, tls=tls, proxy_service="SecureProxy")
    discovered = replace(direct, port=ns, cluster=cluster)
    async with asyncio.timeout(140), AsyncExitStack() as stack:

        async def connect(endpoint: ExtendOptions) -> Session:
            session = await Session.create(options(endpoint))
            stack.push_async_callback(session.close)
            return session

        first = await stack.enter_async_context(member(tmp_path, jar, cluster, ns, a, storage=True))
        observer = await connect(direct)
        assert_route(observer, a, 1)
        cache: NamedCache[str, pof.Int32] = await observer.get_cache("routes")
        assert await cache.put("key", pof.Int32(42)) is None
        await command(first, "verify")
        await check_refusals(tmp_path, discovered, tls)
        await lost_confirmation(direct, cache)
        for abrupt in (False, True):
            b = free_port(ns)
            async with member(tmp_path, jar, cluster, ns, b, storage=False, abrupt=abrupt) as second:
                await command(first, "2")
                await command(second, "2")
                via = await connect(direct)
                assert_route(via, b, 1)
                session = await connect(discovered)
                assert_route(session, b, 1)
                retained: NamedCache[str, pof.Int32] = await session.get_cache("routes")
                assert await retained.get("key") == pof.Int32(42)
                watched: NamedCache[str, pof.Int32] = await via.get_cache("routes")
                values: asyncio.Queue[pof.Int32 | None] = asyncio.Queue()
                removed: list[str] = []
                listener = MapListener[str, pof.Int32]().on_any(lambda event: values.put_nowait(event.new))
                former = MapListener[str, pof.Int32]().on_any(lambda event: removed.append(event.key))
                await watched.add_map_listener(listener, "key")
                await watched.add_map_listener(listener)
                primes: asyncio.Queue[bool] = asyncio.Queue()
                priming = MapListener[str, pof.Int32](priming=True).on_any(
                    lambda event: primes.put_nowait(event.priming)
                )
                await watched.add_map_listener(priming, "key")
                assert await primes.get()
                await watched.add_map_listener(former, "key")
                await watched.remove_map_listener(former, "key")
                front = await watched.near()
                view = await watched.view(Filters.always())
                assert await front.get("key") == await view.get("key") == pof.Int32(42)
                gaps: asyncio.Queue[bool] = asyncio.Queue()
                via.on(SessionLifecycleEvent.DISCONNECTED, lambda: gaps.put_nowait(view.ready))
                events: list[str] = []
                session.on(SessionLifecycleEvent.DISCONNECTED, lambda: events.append("lost"))
                session.on(SessionLifecycleEvent.RECONNECTED, lambda: events.append("ready"))
            await command(first, "1")
            async with asyncio.timeout(25):
                assert await gaps.get() is False
                await view.wait_ready()
                assert await primes.get() and values.empty()
                assert via.capabilities.extend_endpoint == observer.capabilities.extend_endpoint
                assert via.capabilities.extend_generation and via.capabilities.extend_generation >= 2
                assert await cache.put("key", pof.Int32(43)) == pof.Int32(42)
                assert await values.get() == pof.Int32(43) and not await primes.get()
                while await front.get("key") != pof.Int32(43) or await view.get("key") != pof.Int32(43):
                    await asyncio.sleep(0.01)
                assert await cache.put("key", pof.Int32(42)) == pof.Int32(43)
                assert await values.get() == pof.Int32(42) and not removed
                await view.close()
                await front.close()
                await watched.release()
                print(f"Verified Extend subscriptions, near reader and view recovery, abrupt={abrupt}")
            with pytest.raises((OSError, ValueError, asyncio.IncompleteReadError)):
                await retained.get("key")
            assert not session.is_ready()
            assert session.capabilities.extend_endpoint is None
            assert retained.active
            assert await retained.get("key") == pof.Int32(42)
            assert await session.get_cache("routes") is retained
            assert events == ["lost", "ready"]
            assert_route(session, a, 2)
            assert_route(observer, a, 1)
            assert await cache.get("key") == pof.Int32(42)
            await command(first, "verify")
            await session.close()
            await via.close()
            print(f"Verified Extend redirect, scoped discovery, mTLS and retained handle {b} to {a}, abrupt={abrupt}")
