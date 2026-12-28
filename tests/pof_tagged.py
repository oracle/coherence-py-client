# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Typed reads of Java Character, BigDecimal, Object[] and SparseArray."""

from decimal import Decimal
from pathlib import Path
from uuid import uuid4

from coherence import Session, pof

VALUES: dict[str, object] = {
    "char": pof.Char("€"),
    "char_zero": pof.Char("\0"),
    "decimal": pof.BigDecimal.from_decimal(Decimal("1234.5600")),
    "decimal64": pof.BigDecimal.from_decimal(Decimal("123456789.00001")),
    "decimal128": pof.BigDecimal.from_decimal(Decimal("1234567890123456789.123456789")),
    "objarray": pof.ObjectArray(("one", pof.Int64(2), pof.Float64(1.5))),
    "string_array": pof.ObjectArray(("a", "b")),
    "sparse": pof.SparseArray(13, ((3, "a"), (12, "b"))),
}


def frames() -> dict[str, bytes]:
    path = Path(__file__).parent / "fixtures/pof/FutureFixtures.hex"
    return {name: bytes.fromhex(data) for name, data in (line.split() for line in path.read_text().splitlines())}


async def tagged_controls(session: Session, service: str) -> None:
    cache = await session.get_cache(f"{service}-{uuid4().hex}")
    try:
        expected = frames()
        await cache.put_all(VALUES)
        assert {e.key: e.value async for e in await cache.get_all(set(VALUES))} == VALUES
        for name, value in VALUES.items():
            assert await cache.get(name) == value, name
            frame = await cache.encoded().get(name)
            assert frame is not None and bytes(frame) == expected[name], name
            assert await cache.put(name, pof.Int32(0)) == value, name
            assert await cache.remove(name) == pof.Int32(0)
        print(
            f"verified typed POF Character, BigDecimal and tagged arrays on v{session._protocol_version} to {service}"
        )
    finally:
        await cache.release()
