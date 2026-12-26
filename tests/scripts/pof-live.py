# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Live Java interoperability check, one process per operation.

Run with PYTHONPATH=src and arguments HOST PORT CACHE OP. Use a fresh pof-* or
java-* cache and run put, overwrite, get, putall, getall in order. The S1 Account
schema has type 10002 and version 2. Run primitives on its own fresh pof-* cache.
"""

import argparse
import asyncio
from typing import Any
from unittest.mock import patch

from coherence import Options, Session
from coherence import _pof as pof


def account(balance: int) -> pof.UserType:
    return pof.UserType(10002, 2, ((0, "Ada"), (1, pof.Int64(balance)), (2, "EUR")))


def check(actual: object, expected: object) -> None:
    if actual != expected:
        raise AssertionError(f"expected {expected!r}, received {actual!r}")
    print(f"verified {actual!r}")


async def run(host: str, port: int, cache_name: str, op: str) -> None:
    address = f"{host}:{port}"
    options = Options(address=address, scope="", ser_format="pof")
    check(options.address, address)
    session = await Session.create(options)
    try:
        print(f"proxy={session._proxy_version} protocol={session._protocol_version} format={session.format} op={op}")
        check((session._protocol_version, session.format, session.scope), (1, "pof", ""))
        cache = await session.get_cache(cache_name)
        # Trace actual serializer inputs and outputs only in this test driver.
        serializer = session._serializer
        encode = serializer.serialize
        decode = serializer.deserialize

        def trace_send(value: object) -> bytes:
            data = encode(value)
            print("sent", data.hex())
            return data

        def trace_receive(data: bytes) -> Any:
            print("received", data.hex())
            return decode(data)

        with patch.object(serializer, "serialize", trace_send), patch.object(serializer, "deserialize", trace_receive):
            if op == "put":
                check(await cache.put("a", account(42)), None)
            elif op == "overwrite":
                check(await cache.put("a", account(43)), account(42))
            elif op == "get":
                check(await cache.get("a"), account(43))
            elif op == "putall":
                check(await cache.put_all({"a": account(42), "b": account(43)}), None)
            elif op == "getall":
                rows = [(entry.key, entry.value) async for entry in await cache.get_all({"a", "b"})]
                check(len(rows), 2)
                check(dict(rows), {"a": account(42), "b": account(43)})
            elif op == "primitives":
                values: dict[Any, Any] = {
                    pof.Int32(1): "a\0🌍",
                    pof.Int64(1): pof.Int64(2**53 + 1),
                    True: False,
                    pof.Float32(0.0): "positive",
                    pof.Float32(-0.0): "negative",
                    pof.Float64(-0.0): "double",
                    "binary": pof.Binary(b"\x00\x01"),
                    "bytes": b"\x00\x01",
                }
                check(await cache.get("absent"), None)
                try:
                    await cache.put("unsupported", 1)
                except pof.UnsupportedType:
                    check(await cache.get("unsupported"), None)
                else:
                    raise AssertionError("An ambiguous numeric type was accepted")
                for key, value in values.items():
                    check(await cache.put(key, value), None)
                    check(await cache.get(key), value)
                check(await cache.size(), len(values))
                check(await cache.put(pof.Int32(1), "changed"), values[pof.Int32(1)])
                check(await cache.get(pof.Int64(1)), values[pof.Int64(1)])
                await cache.put_all(values)
                rows = [(entry.key, entry.value) async for entry in await cache.get_all(set(values))]
                check(len(rows), len(values))
                check(dict(rows), values)
                check(await cache.put_if_absent("binary", "other"), values["binary"])
                check(await cache.replace("binary", "new"), values["binary"])
                check(await cache.remove("binary"), "new")
                check(await cache.remove("binary"), None)
            else:
                raise ValueError(f"Unknown operation {op}")
    finally:
        await session.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("host")
    parser.add_argument("port", type=int)
    parser.add_argument("cache")
    parser.add_argument("op", choices=["put", "overwrite", "get", "putall", "getall", "primitives"])
    args = parser.parse_args()
    asyncio.run(asyncio.wait_for(run(args.host, args.port, args.cache, args.op), 45))
