# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Independent Python S4 process checks on the pinned Java S2 storage and proxy members."""

import asyncio
import hashlib
import json
import os
import sys
from contextlib import asynccontextmanager
from time import monotonic
from typing import Any, AsyncIterator
from uuid import uuid4

from tests.unit.pof_manifest import MANIFEST, load_manifest

from .values import Object


class Driver:
    def __init__(self, process: asyncio.subprocess.Process):
        self.hello: Object = {}
        self.process = process
        self.counter = 0

    async def call(self, op: str, *, error: str | None = None, **args: Any) -> Object:
        self.counter += 1
        request = dict(id=str(self.counter), op=op, args=args)
        reader, writer = self.process.stdout, self.process.stdin
        assert reader and writer
        async with asyncio.timeout(20):
            writer.write(json.dumps(request).encode() + b"\n")
            await writer.drain()
            response = json.loads(await reader.readline())
        assert response["id"] == request["id"] and type(response["ms"]) is int, response
        assert response["ok"] is (error is None), (op, args, response)
        if error:
            assert response["error"]["code"] == error, response
            return {}
        result: Object = response["result"]
        return result

    async def expect(self, op: str, expected: Object, **args: Any) -> None:
        async with asyncio.timeout(6):
            while await self.call(op, **args) != expected:
                await asyncio.sleep(0.01)


@asynccontextmanager
async def peer(
    port: str, cache: str, wire: str, role: str, protocol: str, *, near: bool = True
) -> AsyncIterator[Driver]:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "tests.conformance.peer",
        "127.0.0.1",
        port,
        cache,
        wire,
        role,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        env={**os.environ, "PY_S4_NEAR": "invalidate" if near else "off"},
    )
    driver = Driver(process)
    try:
        hello = await driver.call("hello", contractVersion=1, protocol=protocol)
        assert (hello["role"], hello["format"], hello["protocol"]) == (role, wire, protocol)
        assert hello["capabilities"]["accountV1Edit"] == (wire == "pof")
        assert hello["capabilities"]["nearCache"] is near
        assert hello["fixture"] == dict(
            revision=load_manifest()["revision"], sha256=hashlib.sha256(MANIFEST.read_bytes()).hexdigest()
        )
        driver.hello = hello
        yield driver
        await driver.call("close")
        async with asyncio.timeout(5):
            assert await process.wait() == 0
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


async def scores(storage: Any, port: str, wire: str, service: str, protocol: str) -> Object:
    cache = f"{service}-s4-{uuid4().hex}"
    sub = dict(subscriptionId="scores")

    def java(command: str) -> str:
        return str(storage.request(f"s4 {cache} {command}", "S4"))

    def score(value: int) -> Any:
        return value if wire == "json" else dict(root="Integer", value=value)

    def lookup(value: int | None) -> Object:
        return dict(present=False) if value is None else dict(present=True, value=score(value))

    condition = dict(kind="greaterThan", threshold=score(10))
    filters = [dict(mask=m, id=m, lite=m == 20, predicate=condition) for m in (20, 41)]
    async with (
        peer(port, cache, wire, "writer", protocol) as writer,
        peer(port, cache, wire, "reader", protocol) as reader,
        peer(port, cache, wire, "subscriber", protocol) as watch,
    ):
        put = writer.call
        ambiguous = dict(previous=dict(present=None, value=None), presenceSource="unavailable")
        assert await put("put", key="n", value=None) == ambiguous
        assert await put("remove", key="n") == ambiguous
        assert (await put("put", key="n", value=None, preflightPresence=True))["previous"] == dict(present=False)
        assert await reader.call("get", key="n") == dict(present=True, value=None)
        assert (await put("remove", key="n", preflightPresence=True))["previous"] == dict(present=True, value=None)
        assert await reader.call("get", key="n") == dict(present=False)
        typed = [
            score(0),
            dict(root="Boolean", value=False),
            dict(root="String", value="🥁"),
            dict(root="Long", value="9007199254740993"),
        ]
        for item in ([0, False, "🥁"] if wire == "json" else typed):
            assert await put("put", key="t", value=item) == ambiguous
            actual = await reader.call("get", key="t")
            assert actual == dict(present=True, value=item) and type(actual["value"]) is type(item)
            assert (await put("remove", key="t"))["previous"] == actual
        assert await watch.call("subscribe", **sub, filters=filters, view=True) == dict(
            acknowledged=True, generation=1, subscriptions=["scores"], viewReady=True
        )
        generation, cursor, volume = 1, 0, 0

        async def check(value: int | None) -> None:
            expected = [dict(key="k", value=score(value))] if value is not None and value > 10 else []
            assert await reader.call("get", key="k") == lookup(value)
            assert await reader.call("query", predicate=condition) == dict(entries=expected)
            await watch.expect("nearGet", lookup(value), key="k")
            await watch.expect("snapshot", dict(entries=expected, state="ready", generation=generation), **sub)

        async def change(old: int | None, new: int | None, action: str, *, external: bool = False) -> None:
            nonlocal cursor, volume
            if external:
                result = java("remove" if new is None else f"put {new}")
                assert result == ("null" if old is None else str(old))
            else:
                args: Object = dict(key="k", preflightPresence=True)
                prior = await (put("remove", **args) if new is None else put("put", value=score(new), **args))
                assert prior == dict(previous=lookup(old), presenceSource="preflight-serialized"), prior
                assert java("get") == ("null" if new is None else str(new))
            if action != "ignore":
                mask = 41 if action == "upsert" else 20
                kind = "insert" if old is None else "delete" if new is None else "update"
                actual = await watch.call("events", **sub, generation=generation, afterSequence=cursor, waitMs=4000)
                cursor += 1
                volume += 1
                row = dict(
                    **sub,
                    generation=generation,
                    sequence=cursor,
                    filterId=mask,
                    mask=mask,
                    lite=mask == 20,
                    key="k",
                    type=kind,
                )
                if mask == 41:
                    row.update(old=lookup(old), new=lookup(new))
                assert actual == dict(events=[row], nextSequence=cursor), (actual, row)
            await check(new)

        cases = load_manifest()["view"]["events"]
        for case in cases:
            old, new = case["old"], case["new"]
            if old is not None:
                await change(None, old, "upsert" if old > 10 else "ignore")
            await change(old, new, case["action"], external=True)
            # A same-key upsert and deletion expose stray events after ignored changes.
            await change(new, 31, "upsert")
            await change(31, None, "remove")
        await change(None, 12, "upsert", external=True)
        recovery = []
        for value in (13, 14, 15):
            assert await watch.call("interrupt", **sub) == dict(
                generation=generation, state="interrupted", reconnectHeld=True
            )
            await watch.call("snapshot", error="INTERRUPTED", **sub)
            assert java(f"put {value}") == str(value - 1)
            start = monotonic()
            ready = await watch.call("resume", **sub)
            recovery.append(round((monotonic() - start) * 1000, 2))
            assert ready == dict(generation=generation + 1, state="ready", subscriptions=["scores"], viewReady=True)
            old_poll = await watch.call("events", **sub, generation=generation, afterSequence=max(0, cursor - 1))
            assert old_poll["nextSequence"] == cursor and len(old_poll["events"]) == min(1, cursor)
            generation, cursor = generation + 1, 0
            await check(value)
        await change(15, 0, "remove")
        await change(0, 31, "upsert", external=True)
        await change(31, None, "remove", external=True)
        assert await watch.call("events", **sub, generation=generation, afterSequence=cursor, waitMs=10) == dict(
            events=[], nextSequence=cursor
        )
        assert (await watch.call("unsubscribe", **sub))["acknowledged"]
        await watch.call("events", **sub, generation=generation, afterSequence=cursor, error="CLOSED")
        assert not (await watch.call("subscribe", **sub, filters=filters, view=False))["viewReady"]
        assert java("put 12") == "null"
        polled = await watch.call("events", **sub, generation=1, afterSequence=0, waitMs=4000)
        assert polled["events"][0]["filterId"] == 41
        await watch.call("interrupt", **sub)
        assert java("put 17") == "12"
        assert not (await watch.call("resume", **sub))["viewReady"]
        assert java("remove") == "17"
        polled = await watch.call("events", **sub, generation=2, afterSequence=0, waitMs=4000)
        assert polled["events"][0]["filterId"] == 20
        assert (await watch.call("unsubscribe", **sub))["acknowledged"]
        return dict(
            cache=cache,
            transitions=len(cases),
            viewEvents=volume,
            recoveryMs=recovery,
            eventOnly=2,
            client=writer.hello["client"],
            fixture=writer.hello["fixture"],
        )


async def evolution(storage: Any, port: str, service: str, protocol: str) -> Object:
    name = f"{service}-s4-{uuid4().hex}"
    account: Object = dict(typeId=10002, version=2, fields=dict(owner="Ada", balance="42", currency="EUR"))
    frames = {v["id"]: v["framedHex"] for v in load_manifest()["vectors"]}
    expected = [frames[k] for k in ("account-v2", "account-v2-after-v1-edit")]
    if service == "java":
        expected = storage.request("reference", "REFERENCE").split()
    async with (
        peer(port, name, "pof", "writer", protocol) as writer,
        peer(port, name, "pof", "reader", protocol) as reader,
        peer(port, name, "pof", "subscriber", protocol, near=False) as watch,
    ):
        sub = dict(subscriptionId="accounts")
        filters = [dict(id=41, predicate=dict(kind="always"), mask=41, lite=False)]
        assert (await watch.call("subscribe", **sub, filters=filters, view=True))["viewReady"]
        await watch.call("nearGet", key="a", error="UNSUPPORTED")
        await writer.call("put", key="a", value=account)
        inserted = await watch.call("events", **sub, generation=1, afterSequence=0, waitMs=4000)
        assert inserted["events"][0]["new"] == dict(present=True, value=account)
        await watch.call("interrupt", **sub)
        assert await watch.call("events", **sub, generation=1, afterSequence=0) == inserted
        assert (await watch.call("resume", **sub))["viewReady"]
        assert (await watch.call("snapshot", **sub))["entries"] == [dict(key="a", value=account)]
        assert storage.request(f"observe {name} a", "VALUE") == expected[0]
        edit = await reader.call("editAccountV1", key="a", readerVersion=1, typeId=10002, patch=dict(balance="43"))
        assert edit == dict(value=dict(typeId=10002, version=1, fields=dict(owner="Ada", balance="43")), dataVersion=2)
        assert storage.request(f"observe {name} a", "VALUE") == expected[1]
        assert storage.request(f"s4 {name} readAccount", "S4") == "Ada 43 EUR"
        events = await watch.call("events", **sub, generation=2, afterSequence=0, waitMs=4000)
        (updated,) = events["events"]
        assert updated["old"] == dict(present=True, value=account)
        account["fields"]["balance"] = "43"
        assert await writer.call("get", key="a") == updated["new"] == dict(present=True, value=account)
        await watch.expect("snapshot", dict(entries=[dict(key="a", value=account)], state="ready", generation=2), **sub)
        account["fields"]["balance"] = "9007199254740993"
        assert (await writer.call("put", key="a", value=account))["previous"] == updated["new"]
        assert storage.request(f"s4 {name} readAccount", "S4") == "Ada 9007199254740993 EUR"
        assert (await watch.call("unsubscribe", **sub))["acknowledged"]
    return dict(cache=name, balance="43", currency="EUR", dataVersion=2)


async def run(storage: Any, port: str, core: str) -> None:
    for protocol in ("v0", "v1"):
        for service in ("pof", "java"):
            meta = dict(ce=core, protocol=protocol, storage=service)
            for wire in ("json", "pof"):
                print(
                    json.dumps(
                        dict(s4="scores", format=wire, **meta, **await scores(storage, port, wire, service, protocol))
                    ),
                    flush=True,
                )
            print(
                json.dumps(
                    dict(s4="evolution", format="pof", **meta, **await evolution(storage, port, service, protocol))
                ),
                flush=True,
            )
