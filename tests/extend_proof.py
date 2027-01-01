# Copyright (c) 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Explicit live test for the native Extend cache profile. See tests/fixtures/extend/README.md."""

import asyncio
import hashlib
import os
import socket
import subprocess
from contextlib import AsyncExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

import coherence
from coherence import pof
from coherence._extend import Session
from coherence.pof import PortableField
from coherence.serialization import PofSerializer

FIXTURES = Path(__file__).parent / "fixtures" / "extend"
CORE_SHA256 = "1c973969ab3a469d4aa9d7a4d9a1d6841fb2063ff8766252160f19df6f6fa4cf"


@dataclass(frozen=True)
class Key:
    tenant: str | None
    number: int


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
    context.register(10001, Key, read=lambda r: Key(r.read_string(0), r.read_int64(1)), write=write_key)
    context.register_portable(
        8101, Asset, version=1, fields=[PortableField(0, "number", pof.Int64), PortableField(1, "name", str)]
    )
    context.register_portable(
        8103, Parcel, version=2, fields=[PortableField(0, "insured", bool), PortableField(1, "weight", pof.Int32)]
    )
    return context


async def exchange(port: int) -> None:
    context = old_model()
    codec = PofSerializer(context)
    async with AsyncExitStack() as stack:
        first = await Session.connect(port, context)
        stack.push_async_callback(first.close)
        second = await Session.connect(port, context)
        stack.push_async_callback(second.close)
        cache = await first.ensure("parcels")
        alias = await first.ensure("parcels")
        other = await second.ensure("parcels")
        assert cache is alias and cache is not other
        assert await cache.lookup("missing") is None
        assert await cache.lookup("nullable") == pof.PofFrame(b"\x15\x64")
        assert await cache.lookup("zero") == pof.PofFrame(b"\x15\x41\x00")

        key = Key("shipment", 9000000001)
        original = await cache.lookup(key)
        assert original is not None
        parcel: Parcel = codec.deserialize(original.data)
        assert parcel == Parcel(key.number, "original", True, 12)
        # The freshly generated CE 26.10 object uses the leaf version on all levels.
        assert [parcel.data_version_for(level) for level in (8101, 8102, 8103)] == [5, 5, 5]
        assert codec.serialize(parcel) == original.data
        updated = parcel.with_changes(name="updated", weight=29)
        await cache.put(key, updated)
        await cache.put("python-null", None)
        await cache.remove("nullable")
        assert await other.lookup("nullable") is None
        assert await other.lookup("python-null") == pof.PofFrame(b"\x15\x64")

        await alias.release()
        with pytest.raises(RuntimeError, match="released"):
            await cache.lookup(key)
        fresh = await first.ensure("parcels")
        assert fresh is not cache
        await cache.release()  # stale alias must not release the replacement
        assert await fresh.lookup(key) == pof.PofFrame(codec.serialize(updated))
        await first.close()
        assert await other.lookup(key) == pof.PofFrame(codec.serialize(updated))
        await other.put("written", "survived")


async def public_exchange(port: int) -> None:
    options = coherence.Options(
        transport=coherence.Transport.EXTEND,
        extend=coherence.ExtendOptions(port=port, plaintext=True),
        ser_format="pof",
        pof_context=old_model(),
    )
    async with AsyncExitStack() as stack:
        first = await coherence.Session.create(options)
        stack.push_async_callback(first.close)
        second = await coherence.Session.create(options)
        stack.push_async_callback(second.close)
        cache: coherence.NamedCache[Any, Any] = await first.get_cache("parcels")
        alias: coherence.NamedMap[Any, Any] = await first.get_map("parcels")
        other: coherence.NamedCache[Any, Any] = await second.get_cache("parcels")
        assert alias is cache and other is not cache
        assert first.capabilities == coherence.SessionCapabilities(
            coherence.Transport.EXTEND,
            frozenset({"get", "lookup", "get_or_default", "contains_key", "put", "remove", "release"}),
            extend_messaging_version=3,
            extend_cache_service_version=1,
            extend_named_cache_version=10,
            extend_endpoint=f"127.0.0.1:{port}",
            extend_generation=1,
        )
        assert await alias.lookup("missing") == coherence.ReadResult(False, None)
        assert await cache.lookup("python-null") == coherence.ReadResult(True, None)
        assert await other.lookup("zero") == coherence.ReadResult(True, pof.Int32(0))
        assert await alias.get_or_default("python-null", "absent") is None
        assert await other.get_or_default("missing", "absent") == "absent"
        assert not await cache.contains_key("missing") and await cache.contains_key("python-null")

        assert await cache.put("scratch", "first") is None
        assert await other.put("scratch", None, ttl=0) == "first"
        assert await cache.lookup("scratch") == coherence.ReadResult(True, None)
        assert await cache.put("scratch", "last") is None
        assert await other.remove("scratch") == "last"
        assert await alias.remove("scratch") is None
        with pytest.raises(coherence.OperationNotSupportedError):
            await alias.destroy()
        assert cache.active

        key = Key("shipment", 9000000001)
        original: Parcel = await cache.get(key)
        assert original == Parcel(key.number, "updated", True, 29)
        changed = original.with_changes(weight=31)
        previous: Parcel = await cache.put(key, changed)
        assert previous == original and previous.data_version_for(8102) == 5
        await alias.release()
        assert cache.released and not cache.destroyed
        fresh: coherence.NamedCache[Any, Any] = await first.get_cache("parcels")
        await cache.release()
        assert fresh is not cache and await fresh.get(key) == changed
        await first.close()
        assert fresh.released and other.active
        assert await other.put(key, previous) == changed
        assert await other.get("written") == "survived"
    print("Verified public Extend sessions, previous values, null presence and reacquisition")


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
            if port != exclude:
                return port
    raise RuntimeError("No available loopback port for the Extend proof")


@pytest.mark.asyncio
async def test_java_extend(tmp_path: Path) -> None:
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
    proxy = free_port()
    cluster = free_port(proxy)
    classpath = os.pathsep.join(map(str, [tmp_path, FIXTURES, jar]))
    peer = await asyncio.create_subprocess_exec(
        "java",
        "-Xmx384m",
        "-Djava.net.preferIPv4Stack=true",
        "-Dcoherence.localhost=127.0.0.1",
        "-Dcoherence.wka=127.0.0.1",
        f"-Dcoherence.cluster=py-extend-{os.getpid()}-{proxy}",
        f"-Dcoherence.clusterport={cluster}",
        "-Dcoherence.cacheconfig=server.xml",
        "-Dcoherence.pof.config=pof.xml",
        "-Dcoherence.serializer=pof",
        f"-Dproof.port={proxy}",
        "-cp",
        classpath,
        "sample.Peer",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
    )
    try:
        async with asyncio.timeout(90):
            assert peer.stdout and (await peer.stdout.readline()).strip() == b"READY"
            await exchange(proxy)
            await public_exchange(proxy)
            out, _ = await peer.communicate(b"updated\n")
            assert peer.returncode == 0 and out.strip() == b"VERIFIED"
    finally:
        if peer.returncode is None:
            peer.kill()
            await peer.communicate()
    print(f"Verified native Extend, CE 26.10 {CORE_SHA256}, Java storage readback and exit {peer.returncode}")
