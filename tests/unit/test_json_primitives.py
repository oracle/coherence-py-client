# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Public numeric requests and narrowly scoped JSON result decoding."""

import json
import math
from typing import Any
from unittest.mock import MagicMock

import pytest

from coherence import Aggregators as A
from coherence import Extractors as E
from coherence._aggregate_result import aggregate_decoder
from coherence.aggregator import CompositeAggregator
from coherence.serialization import JSONSerializer
from tests.unit.test_aggregate_final import invoke

CONTROLS = {
    "LongMin": A.long_min,
    "LongMax": A.long_max,
    "LongSum": A.long_sum,
    "DoubleMin": A.double_min,
    "DoubleMax": A.double_max,
    "DoubleSum": A.double_sum,
    "DoubleAverage": A.double_average,
}


@pytest.mark.parametrize("name", CONTROLS)
def test_public_json_numeric_alias(name: str) -> None:
    node = json.loads(JSONSerializer().serialize_control(CONTROLS[name](E.identity()))[1:])
    assert node == {
        "@class": "aggregator." + name,
        "extractor": {"@class": "extractor.IdentityExtractor"},
        "parallel": False,
    }


@pytest.mark.parametrize("version", [0, 1])
@pytest.mark.parametrize("token", [b"2305843009213693953", b"-9223372036854775808", b"9223372036854775807", b"null"])
@pytest.mark.asyncio
async def test_exact_long_results(version: int, token: bytes) -> None:
    expected = json.loads(token)
    result = await invoke(version, JSONSerializer(), A.priority(A.long_sum(E.identity())), b"\x15" + token)
    assert result == expected and type(result) is type(expected)


@pytest.mark.parametrize("version", [0, 1])
@pytest.mark.parametrize(
    "token,expected",
    [
        (b'"NaN"', math.nan),
        (b'"Infinity"', math.inf),
        (b'"-Infinity"', -math.inf),
        (b"-0.0", -0.0),
        (b"0.0", 0.0),
        (b"7", 7.0),
        (b"null", None),
    ],
)
@pytest.mark.asyncio
async def test_scoped_double_results(version: int, token: bytes, expected: Any) -> None:
    result = await invoke(version, JSONSerializer(), A.double_max(E.identity()), b"\x15" + token)
    if expected is None:
        assert result is None
    else:
        assert type(result) is float
        assert math.isnan(result) if math.isnan(expected) else result == expected
        if expected == 0:
            assert math.copysign(1, result) == math.copysign(1, expected)


@pytest.mark.parametrize("version", [0, 1])
@pytest.mark.parametrize(
    "factory,token",
    [
        (A.long_sum, b'"7"'),
        (A.long_min, b"1.0"),
        (A.long_max, b"9223372036854775808"),
        (A.long_sum, b"true"),
        (A.double_sum, b'"7"'),
        (A.double_max, b'"nan"'),
        (A.double_min, b"1e400"),
        (A.double_average, b"NaN"),
        (A.double_sum, b"{}"),
    ],
)
@pytest.mark.asyncio
async def test_malformed_numeric_results(version: int, factory: Any, token: bytes) -> None:
    with pytest.raises(ValueError, match="numeric"):
        await invoke(version, JSONSerializer(), factory(E.identity()), b"\x15" + token)


@pytest.mark.asyncio
async def test_empty_transport_only_for_v1_numeric_scalars() -> None:
    for factory in CONTROLS.values():
        agent = A.priority(factory(E.identity()))
        assert await invoke(1, JSONSerializer(), agent, b"") is None
        with pytest.raises(ValueError):
            await invoke(0, JSONSerializer(), agent, b"")
    with pytest.raises(ValueError):
        await invoke(1, JSONSerializer(), A.long_sum(E.identity()).and_then(A.count()), b"")


def test_nested_numeric_validation_precedes_application_leaf_decoding() -> None:
    codec = JSONSerializer()
    agent = CompositeAggregator([A.count(), A.group_by(E.identity(), A.priority(A.double_max(E.identity())))])
    decode = aggregate_decoder(codec.serialize_control(agent), codec, None)
    assert decode is not None
    spy = MagicMock(side_effect=AssertionError("leaf decoded before validation"))
    codec.deserialize_result = spy  # type: ignore[method-assign]
    with pytest.raises(ValueError, match="numeric"):
        decode(b'\x15[7,{"entries":[{"key":"g","value":"invalid"}]}]')
    spy.assert_not_called()


@pytest.mark.asyncio
async def test_numeric_scope_preserves_unrelated_strings_and_nullable_groups() -> None:
    codec = JSONSerializer()
    agent = CompositeAggregator(
        [A.min(E.identity()), A.group_by(E.identity(), A.long_max(E.identity())), A.double_min(E.identity())]
    )
    result = await invoke(
        1, codec, agent, b'\x15["Infinity",{"entries":[{"value":9007199254740993},{"key":"empty"}]},"-Infinity"]'
    )
    assert result == ["Infinity", {None: 9007199254740993, "empty": None}, -math.inf]
    assert codec.deserialize(b'\x15"Infinity"') == "Infinity"
