# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Native POF uniform containers and Java's tagged fallbacks for nullable data."""

from pathlib import Path
from uuid import uuid4

from coherence import Session, pof
from tests.pof_evolution import edit_future_record

STRINGS = ("", "a", "π")
BIG = (pof.BigInteger(1), pof.BigInteger(2**91))
BINARIES = (pof.Binary(b"\n\x0b"), pof.Binary(b""))
NUMBERS = (-1, 0, 1, 2**31 - 1)
NULLABLE = ("before", None, "after")
AMOUNTS = (("a", pof.Int64(0)), ("b", pof.Int64(2**53 + 1)))

VALUES: dict[str, object] = {
    "strings": pof.UniformCollection(str, STRINGS),
    "integers": pof.UniformCollection(pof.Int32, tuple(map(pof.Int32, NUMBERS))),
    "longs": pof.UniformCollection(pof.Int64, tuple(map(pof.Int64, (-1, 0, 2**53 + 1)))),
    "chars": pof.UniformCollection(pof.Char, tuple(map(pof.Char, "a€\0"))),
    "flags": pof.UniformCollection(bool, (False, True)),
    "shorts": pof.UniformCollection(pof.Int16, (pof.Int16(-1), pof.Int16(32767))),
    "octets": pof.UniformCollection(pof.Octet, (pof.Octet(255), pof.Octet(0))),
    "floats": pof.UniformCollection(pof.Float32, (pof.Float32(-0.0), pof.Float32(1.5))),
    "doubles": pof.UniformCollection(pof.Float64, (pof.Float64(float("-inf")), pof.Float64(1.5))),
    "binary": pof.UniformCollection(pof.Binary, BINARIES),
    "big": pof.UniformCollection(pof.BigInteger, BIG),
    "binaryArray": pof.ObjectArray(BINARIES, pof.Binary),
    "bigArray": pof.ObjectArray(BIG, pof.BigInteger),
    "empty": pof.UniformCollection(pof.Int64, ()),
    "nullable": list(NULLABLE),
    "stringArray": pof.ObjectArray(STRINGS, str),
    "nullableArray": pof.ObjectArray(NULLABLE),
    "boxed": pof.Int32Array(NUMBERS),
    "sparse": pof.SparseArray(18, ((2, "a"), (17, "")), str),
    "keys": pof.UniformMap(str, (("", pof.Int32(1)), ("a", pof.Int64(1)), ("b", None))),
    "map": pof.UniformMap(str, AMOUNTS, pof.Int64),
    "nullableMap": {**dict(AMOUNTS), "c": None},
}


def frames() -> dict[str, bytes]:
    path = Path(__file__).parent / "fixtures/pof/UniformFixtures.hex"
    return {name: bytes.fromhex(data) for name, data in (line.split() for line in path.read_text().splitlines())}


def edited_accounts() -> list[str]:
    prefix = bytes.fromhex("15929c0103004e0341646101422a024e0345555203")
    return [edit_future_record(prefix + frame[1:] + b"\x40").hex() for frame in frames().values()]


def converted(value: object) -> object:
    # Java storage materializes the object and writes a new, tagged POF value.
    if isinstance(value, pof.UniformCollection):
        return list(value.values)
    if isinstance(value, pof.UniformMap):
        return dict(value.entries)
    if isinstance(value, pof.ObjectArray):
        return pof.ObjectArray(value.values)
    if isinstance(value, pof.SparseArray):
        return pof.SparseArray(value.length, value.entries)
    return value


async def uniform_controls(session: Session, service: str) -> None:
    cache = await session.get_cache(f"{service}-{uuid4().hex}")
    try:
        original = frames()
        expected = VALUES if service == "pof" else {key: converted(value) for key, value in VALUES.items()}
        await cache.put_all(VALUES)
        assert {e.key: e.value async for e in await cache.get_all(set(VALUES))} == expected
        for name, value in expected.items():
            assert await cache.get(name) == value, name
            if service == "pof":
                frame = await cache.encoded().get(name)
                assert frame is not None and bytes(frame) == original[name], name
            assert await cache.put(name, pof.Int32(0)) == value, name
            assert await cache.remove(name) == pof.Int32(0)
        print(f"verified uniform POF values on v{session._protocol_version} to {service}")
    finally:
        await cache.release()
