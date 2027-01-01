# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

from pathlib import Path
from typing import Any

import pytest

from coherence import Aggregators as A
from coherence import Extractors as E
from coherence import pof
from coherence._aggregate_result import aggregate_decoder
from coherence.comparator import Comparator, ExtractorComparator, InverseComparator
from coherence.extractor import MultiExtractor
from coherence.serialization import JSONSerializer, PofSerializer
from tests.unit.test_aggregate_results import decode

IDENTITY = E.identity()
REVERSE = InverseComparator()
GROUP = A.group_by_multi(A.count(), "owner", "currency")


def test_shared_java_options() -> None:
    fixture = Path(__file__).parents[1] / "fixtures/pof/QueryOptionFixtures.hex"
    frames = dict(line.split() for line in fixture.read_text().splitlines())
    pof_codec = PofSerializer()
    for name, control in {
        "natural": E.compare("owner", "currency"),
        "reverse": E.compare("owner", "currency", REVERSE),
        "top": A.top_values_by(IDENTITY, REVERSE, 3),
        "group": GROUP,
    }.items():
        assert pof_codec.serialize_control(control).hex() == frames[name]
    assert pof_codec.serialize_control(A.group_by("owner,currency", A.count())).hex() == frames["group"]


@pytest.mark.parametrize("bad", [None, E.key(), E.pof(0), E.extract("a,b"), E.extract("f()", [1]), ""])
def test_comparison_takes_two_materialized_values(bad: Any) -> None:
    with pytest.raises((ValueError, TypeError)):
        E.compare(IDENTITY, bad)


@pytest.mark.parametrize("n", [False, True, 1.1, -1, 0, 2**31])
def test_top_count(n: Any) -> None:
    with pytest.raises(ValueError, match="count"):
        A.top_values_by(IDENTITY, REVERSE, n)


@pytest.mark.parametrize("codec", [JSONSerializer(), PofSerializer()])
def test_validate_mutable_orders_and_groups(codec: Any) -> None:
    bad = Comparator()
    with pytest.raises(TypeError, match="comparator"):
        A.top_values_by(IDENTITY, bad, 1)
    order = ExtractorComparator("length()")
    comparison = E.compare("a", "b", order)
    top = A.top_values_by(IDENTITY, order, 2)
    order.extractor = E.key()
    for control in (comparison, top):
        with pytest.raises(ValueError):
            codec.serialize_control(control)
    for components in ([IDENTITY], [IDENTITY, None], [IDENTITY, MultiExtractor("a,b")]):
        with pytest.raises(ValueError):
            A.group_by_multi(A.count(), *components)
    with pytest.raises(ValueError):
        codec.serialize_control(A.group_by(MultiExtractor([IDENTITY]), A.count()))


def test_json_rows_preserve_distinct_labels_and_validate_children() -> None:
    codec = JSONSerializer()
    frame = b'\x15{"entries":[{"key":[true,null],"value":1},{"key":[1,null],"value":2}]}'
    rows = decode(codec, GROUP, frame)
    assert rows == [((True, None), 1), ((1, None), 2)]
    assert rows[0][0][0] is True and type(rows[1][0][0]) is int
    assert decode(codec, GROUP, b'\x15{"entries":[]}') == []
    child = A.priority(A.reduce(IDENTITY)).and_then(A.count())
    nested = A.priority(A.group_by_multi(child, "a", "b"))
    frame = b'\x15{"entries":[{"key":[null,9007199254740993],"value":[{"entries":[{"key":"k"}]},1]}]}'
    assert decode(codec, nested, frame, [b'\x15"k"']) == [((None, 2**53 + 1), [{"k": None}, 1])]
    with pytest.raises(ValueError, match="Unexpected"):
        decode(codec, nested, frame, [])
    with pytest.raises(ValueError, match="composite"):
        decode(codec, nested, frame.replace(b"},1]", b"}]"))


@pytest.mark.parametrize("label", [b"null", b"1", b'"ab"', b"[]", b"[1]", b"[1,2,3]"])
def test_json_wrong_width(label: bytes) -> None:
    with pytest.raises(ValueError, match="compound"):
        decode(JSONSerializer(), GROUP, b'\x15{"entries":[{"key":' + label + b',"value":1}]}')


def test_compound_groups_require_the_complete_nested_aggregate() -> None:
    grouped = A.group_by_multi(A.count().and_then(A.count()), "a", "b")
    with pytest.raises(ValueError, match="composite"):
        decode(JSONSerializer(), grouped, b'\x15{"entries":[{"key":[1,2],"value":[1]}]}')
    with pytest.raises(pof.PofError, match="composite"):
        decode(PofSerializer(), grouped, bytes.fromhex("155b01 5502 4101 4102 5501 4101"))


def test_pof_row_widths_and_frozen_plan() -> None:
    codec = PofSerializer()
    components = [IDENTITY, E.key()]
    group = A.group_by(MultiExtractor(components), A.count())
    decoder = aggregate_decoder(codec.serialize_control(A.priority(group)), codec, None)
    assert decoder
    components.clear()
    frame = bytes.fromhex("155b02 5502 4101 64 4103 5502 4201 64 4104")
    assert decoder(frame) == [((pof.Int32(1), None), pof.Int32(3)), ((pof.Int64(1), None), pof.Int32(4))]
    assert decoder(bytes.fromhex("15110040")) == []
    with pytest.raises(ValueError, match="compound"):
        decoder(bytes.fromhex("155b01 5501 4101 4103"))
