# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Java primitive array and signed int128 examples shared with the JS client."""

from math import inf, nan
from pathlib import Path
from uuid import uuid4

from coherence import Extractors, Filters, Session, pof

VALUES = {
    "emptyBoolean": pof.BooleanArray(()),
    "shortLimits": pof.Int16Array((-32768, -1, 0, 32767)),
    "longLimits": pof.Int64Array((-(2**63), -1, 0, 2**53 + 1, 2**63 - 1)),
    "floats": pof.Float32Array((-0.0, 0.0, 2.0**-149, inf, nan)),
    "doubles": pof.Float64Array((-0.0, 0.0, 2.0**-1074, -inf, nan)),
    "chars": pof.CharArray((0, 127, 128, 2047, 2048, 65535, 0xD834, 0xDD1E, 0xD800)),
    "minimum": pof.BigInteger(-(2**127)),
    "maximum": pof.BigInteger(2**127 - 1),
    "boolean_array": pof.BooleanArray((True, False)),
    "long_array": pof.Int64Array((4, 5000000000)),
    "int_array": pof.Int32Array((1, 5)),
    "short_array": pof.Int16Array((1, 5)),
    "float_array": pof.Float32Array((1.25, 2.5)),
    "double_array": pof.Float64Array((1.25, 2.5)),
    "char_array": pof.CharArray((97, 98)),
    "bigint": pof.BigInteger(2**91),
    "negative_bigint": pof.BigInteger(-(2**112)),
    "zero_bigint": pof.BigInteger(0),
    "byte_array": bytes((1, 2)),
}


def frames() -> dict[str, bytes]:
    base = Path(__file__).parent / "fixtures/pof"
    return {
        name: bytes.fromhex(data)
        for fixture in ("FutureFixtures.hex", "TypeFixtures.hex")
        for name, data in (line.split() for line in (base / fixture).read_text().splitlines())
        if name in VALUES
    }


async def array_controls(session: Session, service: str) -> None:
    cache = await session.get_cache(f"{service}-{uuid4().hex}")
    try:
        expected = frames()
        await cache.put_all(VALUES)
        rows = {e.key: e.value async for e in await cache.get_all(set(VALUES))}
        assert rows == VALUES
        for name, value in VALUES.items():
            assert await cache.get(name) == value
            frame = await cache.encoded().get(name)
            assert frame is not None and bytes(frame) == expected[name], name
        for name, value in VALUES.items():
            assert await cache.put(name, pof.Int32(0)) == value
            assert await cache.remove(name) == pof.Int32(0)
        # Equal numeric values must address distinct entries and filter operands.
        keys = (pof.Int64(1), pof.BigInteger(1), pof.BigInteger(2**91))
        for key in keys:
            await cache.put(key, key)
        assert await cache.size() == len(keys)
        for key in keys:
            assert await cache.get(key) == key
            predicate = Filters.equals(Extractors.identity(), key)
            assert [k async for k in await cache.keys(predicate)] == [key]
            assert await cache.remove(key) == key
        print(f"verified primitive arrays and BigInteger on v{session._protocol_version} to {service}")
    finally:
        await cache.release()
