# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Pin both versions of actual gRPC request fields to QueryFixtures.java."""

import json
from pathlib import Path
from typing import Any

import pytest

from coherence import Extractors, Filters, Processors
from coherence._pof import Int32, Int64, UnsupportedType
from coherence.cache_service_messages_v1_pb2 import ExecuteRequest, IndexRequest, QueryRequest
from coherence.extractor import MultiExtractor
from coherence.filter import LikeFilter
from coherence.serialization import JSONSerializer, PofSerializer
from tests.unit.test_pof_controls import factories, unpack


def test_query_controls_match_java() -> None:
    path = Path(__file__).parents[1] / "fixtures/pof/QueryFixtures.hex"
    frames = {name: bytes.fromhex(data) for name, data in (line.split() for line in path.read_text().splitlines())}
    identity = Extractors.identity()
    values = {Int32(0), Int64(1)}
    multi = Extractors.extract("owner,balance")
    a, b = factories(PofSerializer())
    controls = {
        "contains": Filters.contains(identity, Int64(1)),
        "containsNull": Filters.contains(identity, None),
        "containsAll": Filters.contains_all(identity, values),
        "containsAny": Filters.contains_any(identity, values),
        "emptyAll": Filters.contains_all(identity, set()),
        "emptyAny": Filters.contains_any(identity, set()),
        "likeDefault": Filters.like(identity, "A%"),
        "likeZero": Filters.like(identity, "A%", "0"),
        "likeCase": Filters.like(identity, "a%", "\0", True),
        "likeEscape": Filters.like(identity, "a!_%", "!", True),
        "likeUnicode": Filters.like(identity, "a£_%", "£"),
        "likeMax": Filters.like(identity, "a%", "\uffff"),
        "likeSmall": Filters.like(identity, "a%", "\x01"),
        "regex": Filters.regex(identity, "A.*"),
        "nested": Filters.contains(multi, Int64(42)).And(Filters.regex("owner", "A.*")),
    }
    assert set(controls) | {"multi", "extractMulti", "projection"} == frames.keys()
    for name, predicate in [
        *controls.items(),
        ("likeDefault", LikeFilter(identity, "A%")),
        ("likeDefault", Filters.like(identity, "A%", "\0")),
        ("likeZero", LikeFilter(identity, "A%", escape_char="0")),
        ("contains", Filters.array_contains(identity, Int64(1))),
        ("containsAll", Filters.array_contains_all(identity, values)),
        ("containsAny", Filters.array_contains_any(identity, values)),
    ]:
        assert a.keys_request(predicate).filter == frames[name]
        assert unpack(b.keys_request(predicate), QueryRequest()).filter == frames[name]
    assert a.remove_index_request(multi).extractor == frames["multi"]
    assert unpack(b.remove_index_request(multi), IndexRequest()).extractor == frames["multi"]
    processor = Processors.extract(multi)
    assert a.invoke_request("a", processor).processor == frames["extractMulti"]
    assert unpack(b.invoke_request("a", processor), ExecuteRequest()).agent == frames["extractMulti"]
    assert PofSerializer().deserialize(frames["projection"]) == ["Ada", Int32(3)]


@pytest.mark.parametrize("escape", ["\0", "0", "!", "\x01", "\x16", "\x17", "£", "中", "\ufffd", "\uffff"])
def test_like_escape_json(escape: str) -> None:
    v0, v1 = factories(JSONSerializer())
    identity = Extractors.identity()
    for predicate in (Filters.like(identity, "0%", escape, True), LikeFilter(identity, "0%", escape, True)):
        payload = v0.keys_request(predicate).filter
        assert unpack(v1.keys_request(predicate), QueryRequest()).filter == payload
        control = json.loads(payload[1:])
        assert control["@class"] == "filter.LikeFilter"
        assert control["value"] == "0%" and control["ignoreCase"] is True
        if escape == "\0":
            assert "escapeChar" not in control
            assert v0.keys_request(Filters.like(identity, "0%", ignore_case=True)).filter == payload
            assert v0.keys_request(LikeFilter(identity, "0%", ignore_case=True)).filter == payload
        else:
            assert control["escapeChar"] == escape


@pytest.mark.parametrize("escape", ["", "xx", "🥁", "\ud800", "\udfff", None, 0])
def test_like_requires_one_java_char(escape: Any) -> None:
    with pytest.raises(ValueError, match="escape"):
        Filters.like("owner", "A%", escape)
    with pytest.raises(ValueError, match="escape"):
        LikeFilter("owner", "A%", escape_char=escape)


def test_pof_rejects_a_mutated_invalid_escape() -> None:
    predicate = LikeFilter("owner", "A%")
    predicate.escapeChar = "xx"
    with pytest.raises(UnsupportedType, match="escape"):
        PofSerializer().serialize_control(predicate)


def test_unsupported_multi_children_and_operands() -> None:
    for control in (
        MultiExtractor([]),
        MultiExtractor([Extractors.extract("substring", [Int32(1)])]),
        Filters.contains("values", 1),
        Filters.contains_any("values", {lambda: None}),
    ):
        with pytest.raises(UnsupportedType):
            PofSerializer().serialize_control(control)
