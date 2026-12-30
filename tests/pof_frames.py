# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Use the Java S1 inputs without registering or constructing an Account."""

import asyncio
from pathlib import Path
from typing import Any
from uuid import uuid4

import grpc

from coherence import CacheOptions, NearCacheOptions, Options, PofFrame, Session
from coherence import _pof as wire
from coherence.event import MapListener
from coherence.pof import PofContext, PofError
from tests.pof_types import Key, register_key
from tests.unit.pof_manifest import load_manifest


def account_frames() -> tuple[PofFrame, PofFrame]:
    cases = {v["id"]: v["framedHex"] for v in load_manifest()["vectors"]}
    first = PofFrame(bytes.fromhex(cases["account-v2"]))
    second = first.with_property(1, PofFrame(bytes.fromhex("15422b")))
    assert second.data.hex() == cases["account-v2-after-v1-edit"].lower()
    return first, second


async def frame_session(port: str, version: int) -> Session:
    context = PofContext()
    register_key(context)
    options = Options(address=f"127.0.0.1:{port}", ser_format="pof", pof_context=context)
    session = await Session.create(options) if version else Session(options)
    assert session._protocol_version == version and session.format == "pof"
    return session


async def operation(session: Session, name: str, op: str, frames: tuple[PofFrame, PofFrame]) -> str:
    cache = (await session.get_cache(name)).encoded()
    first, second = frames
    evidence: list[str] = []

    def sent(frame: PofFrame) -> PofFrame:
        evidence.append("sent " + frame.data.hex())
        return frame

    def received(frame: PofFrame | None, expected: PofFrame | None) -> None:
        assert frame == expected
        evidence.append("received " + ("empty" if frame is None else frame.data.hex()))

    if op == "put":
        # A converting v1 proxy can return a serialized null even for a fresh cache.
        initial = PofFrame(b"\x15\x64") if session._protocol_version and name.startswith("java-") else None
        received(await cache.put("a", sent(first)), initial)
    elif op == "overwrite":
        received(await cache.put("a", sent(second)), first)
    elif op == "get":
        received(await cache.get("a"), second)
    elif op == "putall":
        await cache.put_all({"a": sent(first), "b": sent(second)})
    elif op == "getall":
        expected = {"a": first, "b": second}
        async for entry in await cache.get_all({"a", "b", "missing"}):
            received(entry.value, expected.pop(entry.key))
        assert not expected
    else:
        raise ValueError(op)
    return "\n".join(evidence)


async def controls(session: Session, service: str, first: PofFrame) -> None:
    parent = await session.get_cache(f"{service}-{uuid4().hex}")
    cache = parent.encoded()
    assert await cache.get("missing") is None
    null = PofFrame(b"\x15\x64")
    await cache.put("null", null)
    assert await cache.get("null") == null and await parent.contains_key("null")
    assert await cache.put("null", first) == null
    await parent.put("octets", first.data)
    assert await cache.get("octets") == PofFrame(wire.encode(first.data))
    assert await parent.get("octets") == first.data

    # Java Object[]{1L, 0L}, three widths of BigDecimal, and a boxed character.
    path = Path(__file__).parent / "fixtures/pof/AggregationFixtures.hex"
    values = {
        key: PofFrame(bytes.fromhex(data))
        for key, data in (line.split() for line in path.read_text().splitlines())
        if key in ("topResult", "sumResult", "averageResult", "largeResult")
    }
    assert len(values) == 4
    values["char"] = PofFrame(bytes.fromhex("154dc2a3"))
    await cache.put_all(values)
    assert {e.key: e.value async for e in await cache.get_all(set(values))} == values
    assert await cache.put("char", values["topResult"]) == values["char"]
    assert await cache.get("char") == values["topResult"]

    await cache.put("a", first)
    if session._protocol_version:
        try:
            await cache.put_all({"a": null, "b": first}, ttl=2000)
        except ValueError as error:
            assert "v1 put_all" in str(error)
        else:
            raise AssertionError("Unsafe v1 expiring batch was accepted")
        assert await cache.get("a") == first and not await parent.contains_key("b")
    else:
        await cache.put_all({"a": first, "b": first}, ttl=60000)
        assert await cache.get("a") == await cache.get("b") == first
    for value in (
        PofFrame(bytes.fromhex("15939c010040")),
        PofFrame(wire.encode(wire.UserType(10002, 2, ((0, "Ada"), (1, "invalid"), (2, "EUR"))))),
    ):
        if service == "pof":
            assert await cache.put("a", value) == first
            assert await cache.get("a") == value
            try:
                await parent.get("a")
            except PofError:
                pass
            else:
                raise AssertionError("Typed read of an unregistered record succeeded")
            assert await cache.put("a", first) == value
        else:
            try:
                await cache.put("a", value)
            except Exception as error:
                # v1 reports the server's error field as Exception.
                if type(error) is not Exception and not isinstance(error, grpc.aio.AioRpcError):
                    raise
                print(f"rejected incompatible Account on v{session._protocol_version}: {str(error)[:170]}")
            else:
                raise AssertionError("Java conversion accepted an unsupported record")
            assert await cache.get("a") == first
            assert await cache.put("a", first) == first

    if service == "pof":
        key = Key(2**53 + 1, "west")
        assert await cache.put(key, first) is None
        assert await cache.get(key) == first
        assert [(e.key, e.value) async for e in await cache.get_all({key})] == [(key, first)]
    await parent.release()
    print(f"verified encoded controls on v{session._protocol_version} to {service}")


async def front_and_reconnect(session: Session, first: PofFrame) -> None:
    opts = CacheOptions(near_cache_options=NearCacheOptions(mode="invalidate", high_units=5))
    parent: Any = await session.get_cache(f"pof-{uuid4().hex}", opts)
    cache = parent.encoded()
    changes: asyncio.Queue[str] = asyncio.Queue()
    listener: MapListener[Any, Any] = MapListener().on_any(lambda event: changes.put_nowait(event.description))
    await parent.add_map_listener(listener, lite=True)
    await parent.put("a", "resident")
    assert await asyncio.wait_for(changes.get(), 5) == "insert"
    assert await parent.get("a") == "resident"
    stats = parent.near_cache_stats
    assert stats.size == 1
    assert await cache.get("a") == PofFrame(wire.encode("resident"))
    assert await cache.put("a", first) == PofFrame(wire.encode("resident"))
    assert await asyncio.wait_for(changes.get(), 5) == "update"
    assert stats.size == stats.hits == 0 and stats.puts == 1
    manager = parent._events_manager
    generation = manager._generation
    stream = parent._stream_handler._stream if session._protocol_version else manager._event_stream
    stream.cancel()
    async with asyncio.timeout(10):
        while manager._generation == generation:
            await asyncio.sleep(0.01)
        await manager._wait_ready()
    assert await cache.get("a") == first
    assert stats.size == stats.hits == 0 and stats.puts == 1
    await parent.release()
    print(f"verified encoded near-cache isolation and recovery on v{session._protocol_version}")
