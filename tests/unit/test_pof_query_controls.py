# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Pin both versions of actual gRPC request fields to QueryFixtures.java."""

from pathlib import Path

import pytest

from coherence import Extractors, Filters, Processors
from coherence._pof import Int32, Int64, UnsupportedType
from coherence.cache_service_messages_v1_pb2 import ExecuteRequest, IndexRequest, QueryRequest
from coherence.extractor import MultiExtractor
from coherence.serialization import PofSerializer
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
        "likeDefault": Filters.like(identity, "A%", "\0"),
        "likeZero": Filters.like(identity, "A%"),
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


@pytest.mark.parametrize("escape", ["", "xx", "🥁", "\ud800"])
def test_like_requires_one_java_char(escape: str) -> None:
    with pytest.raises(UnsupportedType, match="escape"):
        PofSerializer().serialize_control(Filters.like("owner", "A%", escape))


def test_unsupported_multi_children_and_operands() -> None:
    for control in (
        MultiExtractor([]),
        MultiExtractor([Extractors.extract("substring", [Int32(1)])]),
        Filters.contains("values", 1),
        Filters.contains_any("values", {lambda: None}),
    ):
        with pytest.raises(UnsupportedType):
            PofSerializer().serialize_control(control)
