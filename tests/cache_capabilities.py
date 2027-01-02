# Copyright (c) 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.
"""Public guarded API on two storage owners and a separate serving proxy.

Run as a module with a separately verified classpath manifest and new output
directory. No artifact discovery, download, release or shared fixture mutation.
"""

import argparse
import asyncio
import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import grpc

from coherence import Aggregators, CapabilityState, Options, Session, VerifiedV1Expiry
from coherence import cache_service_messages_v1_pb2 as pb
from coherence import messages_pb2 as legacy
from coherence import pof
from coherence._messaging import unpack
from coherence.proxy_service_v1_pb2_grpc import ProxyServiceStub
from coherence.services_pb2_grpc import NamedCacheServiceStub
from tests.capabilities_cluster import Cluster, save, sha


class Recorded:
    def __init__(self, rpc: Any, out: Path, label: int, owner: Any):
        self.rpc, self.out, self.label, self.owner = rpc, out, label, owner
        self.held_id = None

    def record(self, direction: str, message: Any) -> None:
        with self.out.open("a") as file:
            print(json.dumps([self.label, direction, message.SerializeToString().hex()]), file=file)

    async def write(self, message: Any) -> None:
        self.record("write", message)
        if message.HasField("message"):
            body = unpack(message.message, pb.NamedCacheRequest())
            if body.type == pb.ExecuteGuarded and self.owner.hold:
                self.held_id = message.id
        await self.rpc.write(message)

    async def read(self) -> Any:
        message = await self.rpc.read()
        if message is not grpc.aio.EOF:
            self.record("read", message)
            if message.id == self.held_id:
                self.owner.received.set()
                await self.owner.resume.wait()
        return message

    def cancel(self) -> Any:
        return self.rpc.cancel()


class RecordingStub:
    def __init__(self, channel: Any, recorder: Any):
        self.stub, self.recorder = ProxyServiceStub(channel), recorder

    def subChannel(self, **kwargs: Any) -> Recorded:
        self.recorder.sequence += 1
        return Recorded(self.stub.subChannel(**kwargs), self.recorder.out, self.recorder.sequence, self.recorder)


class Recorder:
    def __init__(self, out: Path):
        self.out, self.sequence, self.hold = out, 0, False
        self.received, self.resume = asyncio.Event(), asyncio.Event()

    def stub(self, channel: Any) -> RecordingStub:
        return RecordingStub(channel, self)


async def storage(cluster: Cluster, name: str, key: str, expected: str) -> None:
    command = f"get {name} {key} {expected}"
    for role, process in cluster.procs.items():
        process.stdin.write((command + "\n").encode())
        await process.stdin.drain()
        response = await cluster.read(role)
        assert response == ["VALUE", role, command, expected], response


async def cell(cluster: Cluster, fmt: str, store: str) -> None:
    output = cluster.out / (fmt + "-" + store)
    output.mkdir()
    recorder = Recorder(output / "wire.jsonl")
    member = cluster.meta["proxy"][2]
    options = Options(
        address=f"127.0.0.1:{cluster.grpc}",
        ser_format=fmt,
        request_timeout_seconds=15,
        guarded_cache_operations=True,
        verified_v1_expiry=[VerifiedV1Expiry(member, bulk=True, conditional=True)],
    )
    session = await Session.create(options)
    channel = grpc.aio.insecure_channel(options.address)
    observer = NamedCacheServiceStub(channel)
    name = store + "-py601-" + fmt
    cache: Any = await session.get_cache(name)
    codec = cache._serializer
    number = pof.Int64 if fmt == "pof" else int

    async def seen(key: str, expected: Any) -> None:
        reply = await observer.get(legacy.GetRequest(cache=name, format=fmt, key=codec.serialize_key(key)), timeout=10)
        assert reply.present and codec.deserialize(reply.value) == expected

    try:
        with (
            patch("coherence.capabilities.ProxyServiceStub", side_effect=recorder.stub),
            patch("coherence.ordered_pages.ProxyServiceStub", side_effect=recorder.stub),
        ):
            assert session.capabilities.grpc_cache_version == 1
            await cluster.witness("before", name)
            reports = await cache.probe_capabilities(1, 2, 3, 4, 5, 0xFFFFFFFE)
            assert [r.effective for r in reports] == [CapabilityState.SUPPORTED] * 4 + [
                CapabilityState.UNSUPPORTED,
                CapabilityState.UNKNOWN,
            ]
            assert all(r.grpc_cache_version == 4 for r in reports)
            assert all(r.client_supported and r.protocol_supported and r.deployment_allowed for r in reports[:4])
            assert not reports[-1].client_supported
            # Public calls retain -1 and positive expiry. An independent v0
            # observer sees exact values before and after expiration.
            await cache.put_all({"a": number(1), "b": number(2)}, ttl=-1)
            assert await cache.put_if_absent("a", number(9), ttl=-1) == number(1)
            assert await cache.put_if_absent("c", number(3), ttl=-1) is None
            await seen("a", number(1))
            async with cache.write_bundler(max_size=2, delay_millis=20) as bundle:
                await asyncio.gather(bundle.put("d", number(4), ttl=-1), bundle.put("e", number(5), ttl=-1))
            async with cache.ordered_pages(2, target="key") as pages:
                rows = [row.key async for page in pages for row in page]
            assert rows == ["a", "b", "c", "d", "e"], rows
            definition = cache.continuous_aggregation(Aggregators.count())
            await definition.register()
            assert await definition.query() == (pof.Int32(5) if fmt == "pof" else 5)
            await definition.remove()
            await cache.put_all({"expires-bulk": number(10)}, ttl=1000)
            assert await cache.put_if_absent("expires-conditional", number(11), ttl=1000) is None
            await seen("expires-bulk", number(10))
            await seen("expires-conditional", number(11))
            async with asyncio.timeout(10):
                while await cache.contains_key("expires-bulk") or await cache.contains_key("expires-conditional"):
                    await asyncio.sleep(0.05)
            await storage(cluster, name, "expires-bulk", "absent")
            await storage(cluster, name, "expires-conditional", "absent")
            # A successful peer read is the storage witness, not cancellation.
            recorder.hold = True
            pending = asyncio.create_task(cache.put_all({"held": number(77)}, ttl=-1))
            await asyncio.wait_for(recorder.received.wait(), 10)
            await seen("held", number(77))
            await storage(cluster, name, "held", "77")
            pending.cancel()
            try:
                await pending
            except asyncio.CancelledError as error:
                from coherence import CacheOperationOutcomeUnknown

                assert isinstance(error.__cause__, CacheOperationOutcomeUnknown)
            else:
                raise AssertionError("Cancellation was ignored")
            recorder.hold = False
            await observer.put(
                legacy.PutRequest(
                    cache=name, format=fmt, key=codec.serialize_key("held"), value=codec.serialize(number(78))
                ),
                timeout=10,
            )
            assert await cache.get("held") == number(78)
            await storage(cluster, name, "held", "78")
            await cluster.witness("after", name)
            # Release changes local lifetime only; diagnostics cannot authorize
            # another handle. Destroy and a fresh ensure require fresh evidence.
            await cache.release()
            cache = await session.get_cache(name)
            assert (await cache.probe_capabilities(2))[0].effective == CapabilityState.SUPPORTED
            assert await cache.get("held") == number(78)
            await cache.destroy()
            cache = await session.get_cache(name)
            assert await cache.is_empty()
            assert (await cache.probe_capabilities(2))[0].effective == CapabilityState.SUPPORTED
            none = await session.get_cache("none-py601-" + fmt + "-" + store)
            assert [r.effective for r in await none.probe_capabilities(1, 2, 3, 4)] == [CapabilityState.UNAVAILABLE] * 4
            await none.release()
            assert session.capabilities.grpc_cache_version == 1
            save(output / "result.json", dict(status="PASS", format=fmt, storage=store, streams=recorder.sequence))
    finally:
        await cache.release()
        await session.close()
        await channel.close()


async def run(manifest: Path, output: Path) -> None:
    profile = json.loads(manifest.read_text())
    for path in profile["cp"]:
        assert sha(Path(path)) == profile["files"][path], path
    output.mkdir()
    save(output / "inputs.json", {"manifest": str(manifest), "sha256": sha(manifest), "classpath": profile["cp"]})
    cluster = Cluster(output, profile)
    try:
        await cluster.start()
        async with asyncio.timeout(240):
            for fmt in ("json", "pof"):
                for store in ("java", "pof"):
                    await cell(cluster, fmt, store)
        cluster.origins()
    finally:
        await cluster.stop()
    print("PASS four public capability cells:", output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    asyncio.run(run(args.manifest.resolve(), args.output.resolve()))
