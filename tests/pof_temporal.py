# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Calendar and interval fixtures for POF storage."""

from pathlib import Path
from uuid import uuid4

from coherence import Session, pof

LEAP = pof.Date(2000, 2, 29)
VALUES = {
    "date": pof.Date(2026, 1, 2),
    "time": pof.Time(3, 4, 5, 0, "UTC"),
    "timestamp": pof.Timestamp(pof.Date(2026, 1, 2), pof.Time(3, 4, 5, 123000000, "UTC")),
    "year_month": pof.YearMonthInterval(2, 3),
    "time_interval": pof.TimeInterval(4, 5, 6, 700),
    "day_time": pof.DayTimeInterval(1, 4, 5, 6, 700),
    "leap": LEAP,
    "beforeEpoch": pof.Timestamp(pof.Date(1969, 12, 31), pof.Time(23, 59, 59, 999999999, "UTC")),
    "oneNano": pof.Timestamp(LEAP, pof.Time(0, 0, 0, 1, "UTC")),
}


def frames() -> dict[str, bytes]:
    base = Path(__file__).parent / "fixtures/pof"
    return {
        name: bytes.fromhex(data)
        for fixture in ("FutureFixtures.hex", "TypeFixtures.hex")
        for name, data in (line.split() for line in (base / fixture).read_text().splitlines())
        if name in VALUES or name == "fields"
    }


async def temporal_controls(session: Session) -> None:
    cache = await session.get_cache(f"pof-{uuid4().hex}")
    try:
        expected = frames()
        await cache.put_all(VALUES)
        assert {e.key: e.value async for e in await cache.get_all(set(VALUES))} == VALUES
        for name, value in VALUES.items():
            assert await cache.get(name) == value
            frame = await cache.encoded().get(name)
            assert frame is not None and bytes(frame) == expected[name], name
            assert await cache.put(name, pof.Int32(0)) == value
            assert await cache.remove(name) == pof.Int32(0)
        print(f"verified typed POF calendar and interval values on v{session._protocol_version}")
    finally:
        await cache.release()
