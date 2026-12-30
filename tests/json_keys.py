# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Exercise JSON key identity with independent writers on the two S2 storage formats."""

import asyncio
from dataclasses import dataclass
from typing import Any
from unittest.mock import patch
from uuid import uuid4

from coherence import CacheOptions, Filters, NearCacheOptions, Options, Processors, Session, pof, serialization
from coherence.event import MapListener
from tests.repair_queries import _AccountKey


@dataclass(frozen=True)
class _OldAccount:
    # A reader can retain extra fields while equality still ignores them.
    owner: str
    balance: int


async def _check(session: Session, writer: Session, service: str, mode: str, case: str, a: Any, b: Any) -> None:
    name = f"{service}-{uuid4().hex}"
    producer = await writer.get_cache(name)
    options = CacheOptions(near_cache_options=NearCacheOptions(high_units=8, mode=mode))
    cache = await session.get_cache(name, options)
    number = int if writer.format == "json" else pof.Int32
    events: list[str] = []
    updated = asyncio.Event()

    def changed(event: Any) -> None:
        events.append("all")
        updated.set()

    try:
        # Construct separately. Python dictionaries merge True with 1 before the call.
        await producer.put(a, number(7))
        await producer.put(b, number(31))
        left, right = a, b
        if case == "account":
            rows = {row.value: row.key async for row in await cache.entries(Filters.always())}
            left, right = rows[7], rows[31]
            assert left == right and vars(left) != vars(right)
        elif case == "wrapped":
            left = 1
            assert [key async for key in await cache.keys(Filters.always())] == [1, 1]
            # Java returns a tagged BigInteger alongside the plain integer.
            # The JSON binding cannot reproduce the tag on this small value.
            try:
                _ = [row async for row in await cache.invoke_all(Processors.extract(), filter=Filters.always())]
            except ValueError as error:
                assert "non-reproducible JSON bulk key" in str(error)
            else:
                raise AssertionError("Lossy JSON bulk reply escaped validation")
            assert await cache.get(left) == 7
            print(f"verified tagged bulk rejection v{session._protocol_version} {service} {mode}")
        else:
            view = await cache.view(Filters.always())
            try:
                assert await view.size() == 2 and await view.get(left) == 7 and await view.get(right) == 31
            finally:
                await view.close()

        first = MapListener().on_any(lambda _: events.append("left"))
        second = MapListener().on_any(lambda _: events.append("right"))
        await cache.add_map_listener(first, left)
        if case != "wrapped":
            await cache.add_map_listener(second, right)
        await cache.add_map_listener(MapListener().on_any(changed))
        assert await cache.get(left) == 7
        if case != "wrapped":
            assert await cache.get(right) == 31

        for value in (56, None):
            events.clear()
            updated.clear()
            if value is None:
                await producer.remove(b)
            else:
                await producer.put(b, number(value))
            await asyncio.wait_for(updated.wait(), 6)
            assert sorted(events) == (["all"] if case == "wrapped" else ["all", "right"]), (case, events)
            assert await cache.get(left) == 7 and await producer.get(a) == number(7)
            if case != "wrapped":
                assert await cache.get(right) == value
        await cache.remove_map_listener(first, left)
        if case != "wrapped":
            await cache.remove_map_listener(second, right)
        await cache.put("reuse", 99)
        assert await cache.get("reuse") == 99 and await producer.get("reuse") == number(99)
    finally:
        await cache.release()
        await producer.release()


async def check_json_keys(port: str, version: int) -> None:
    async def connect(context: pof.PofContext | None = None) -> Session:
        options = Options(address=f"127.0.0.1:{port}", ser_format="pof" if context else "json", pof_context=context)
        return await Session.create(options) if version else Session(options)

    ctx = pof.PofContext().register(
        10002,
        _AccountKey,
        version=2,
        read=lambda r: _AccountKey(r.read_string(0), r.read_int64(1), r.read_string(2)),
        write=_AccountKey.write,
    )
    # Only the observer captures the older binding. Restore the standard fixture immediately.
    with (
        patch.dict(serialization._type_to_alias, {_OldAccount: "account"}),
        patch.dict(serialization._alias_to_type, {"account": _OldAccount}),
    ):
        observer = await connect()
    try:
        writer = await connect()
        try:
            native = await connect(ctx)
            try:
                assert observer._protocol_version == writer._protocol_version == native._protocol_version == version
                for service in ("pof", "java"):
                    for mode in (["invalidate", "update"] if version else ["invalidate"]):
                        for peer, case, left, right in [
                            (writer, "boolean", True, 1),
                            (writer, "integer", 2**53, 2**53 + 1),
                            (native, "wrapped", pof.Int32(1), pof.BigInteger(1)),
                            (native, "account", _AccountKey("Ada", 42, "USD"), _AccountKey("Ada", 42, "EUR")),
                        ]:
                            async with asyncio.timeout(25):
                                await _check(observer, peer, service, mode, case, left, right)
                        print(f"verified four JSON key pairs on v{version} {service} {mode}")
            finally:
                await native.close()
        finally:
            await writer.close()
    finally:
        await observer.close()
