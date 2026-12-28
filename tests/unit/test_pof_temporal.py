# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Exact Java POF time zones, fractions, calendar fields and signed intervals."""

from datetime import date, datetime, time, timedelta
from typing import Any, Literal

import pytest

from coherence import pof
from coherence.serialization import PofSerializer
from tests.pof_arrays import VALUES as ARRAYS
from tests.pof_temporal import LEAP, VALUES, frames

FRAMES = frames()


@pytest.mark.parametrize("name", VALUES)
def test_calendar_vectors(name: str) -> None:
    codec = PofSerializer(pof.PofContext())
    value, data = VALUES[name], FRAMES[name]
    assert codec.serialize(value) == data
    assert codec.deserialize(data) == value
    assert codec.serialize(codec.deserialize(data)) == data
    for n in range(len(data)):
        with pytest.raises(pof.PofError):
            codec.deserialize(data[:n])
    with pytest.raises(pof.UnsupportedType):
        codec.serialize_key(value)
    with pytest.raises(pof.UnsupportedType):
        codec.deserialize_key(data)


def test_java_portable_fields() -> None:
    # JS TypeFixtures uses this exact indexed layout, including omitted 14 and explicit null 15.
    offset = pof.Time(12, 34, 56, 123456789, pof.ZoneOffset(-3, 30))
    fields = {
        0: pof.BooleanArray((False, True)),
        1: bytes([255, 0]),
        2: pof.Int16Array((-1, 0)),
        3: pof.Int32Array((-1, 0)),
        4: pof.Int64Array((-(2**63), 2**63 - 1)),
        5: pof.Float32Array((-0.0, 2.0**-149)),
        6: pof.Float64Array((float("-inf"), float("nan"))),
        7: pof.CharArray((97, 0, 0x20AC, 0xD834, 0xDD1E)),
        8: pof.BigInteger(0),
        9: pof.BigInteger(1),
        10: LEAP,
        11: offset,
        12: pof.Timestamp(LEAP, offset),
        13: ARRAYS["emptyBoolean"],
        15: None,
        16: pof.Timestamp(LEAP, pof.Time(4, 5, 6)),
    }
    codec = PofSerializer()
    record = pof.UserType(10006, 0, tuple(fields.items()))
    assert codec.serialize(record) == FRAMES["fields"]
    assert codec.deserialize(FRAMES["fields"]) == record


def test_time_zone_and_precision() -> None:
    codec = PofSerializer()
    zones: list[Literal["UTC"] | pof.ZoneOffset | None] = [
        None,
        "UTC",
        pof.ZoneOffset(0),
        pof.ZoneOffset(0, 30),
        pof.ZoneOffset(-23, 59),
    ]
    times = [pof.Time(1, 2, 3, nanos, zone) for zone in zones for nanos in (0, 1, 999000000, 999999999)]
    assert len(set(map(codec.serialize, times))) == len(times)
    assert codec.deserialize(codec.serialize(times)) == times
    assert codec.serialize(pof.Time(1, 2, 3, 1000000)) == bytes.fromhex("15510102030100")
    assert codec.serialize(pof.Time(1, 2, 3, 1)) == bytes.fromhex("15510102034000")


@pytest.mark.parametrize(
    "value",
    [
        pof.Date(0, 2, 29),
        pof.Date(-(2**31), 1, 1),
        pof.Date(2**31 - 1, 12, 31),
        pof.Time(23, 59, 60),
        pof.YearMonthInterval(0, -11),
        pof.TimeInterval(-23, 59, 59, 999999999),
        pof.DayTimeInterval(-1, 1, 2, 3),
        pof.DayTimeInterval(0, 0, 0, 0, -1),
    ],
)
def test_raw_calendar_range(value: Any) -> None:
    codec = PofSerializer()
    assert codec.deserialize(codec.serialize(value)) == value


@pytest.mark.parametrize(
    "constructor,args",
    [
        (pof.Date, (2**31, 1, 1)),
        (pof.Date, (2026, True, 2)),
        (pof.Date, (1900, 2, 29)),
        (pof.Time, (1, 2, 3, 1.0)),
        (pof.Time, (0, 0, 0, 0, "PST")),
        (pof.ZoneOffset, (0, -10)),
        (pof.Timestamp, (LEAP, None)),
        (pof.TimeInterval, (1, -2, 3)),
        (pof.DayTimeInterval, (1, -1, 2, 3)),
    ],
)
def test_invalid_components(constructor: Any, args: tuple[object, ...]) -> None:
    with pytest.raises(pof.PofError):
        constructor(*args)


def test_no_implicit_datetime_conversions() -> None:
    for value in (date(2000, 2, 29), time(3, 4), datetime(2000, 2, 29), timedelta(seconds=1), pof.ZoneOffset(5)):
        with pytest.raises(pof.UnsupportedType):
            PofSerializer().serialize(value)
