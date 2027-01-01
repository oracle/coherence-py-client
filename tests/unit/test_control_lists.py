# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Control construction owns outer lists while retaining child references."""

from typing import Any

import pytest

from coherence import Aggregators as A
from coherence import Extractors as E
from coherence import Filters as F
from coherence import Processors as P
from coherence import pof
from coherence.aggregator import CompositeAggregator, ScriptAggregator
from coherence.comparator import ChainedComparator, SafeComparator
from coherence.extractor import ChainedExtractor, MultiExtractor, UniversalExtractor
from coherence.filter import AllFilter, AnyFilter
from coherence.processor import CompositeProcessor, MethodInvocationProcessor, ScriptProcessor
from coherence.serialization import JSONSerializer, PofSerializer, Serializer


@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize("kind", ["all", "any", "multi", "chain", "aggregate", "processor", "comparator"])
def test_replacing_a_caller_element_does_not_change_an_existing_control(native: bool, kind: str) -> None:
    codec: Serializer = PofSerializer() if native else JSONSerializer()
    number = pof.Int32 if native else int
    builders: dict[str, Any] = {
        "all": (AllFilter, F.equals(E.identity(), number(7)), F.always()),
        "any": (AnyFilter, F.equals(E.identity(), number(7)), F.always()),
        "multi": (MultiExtractor, E.identity(), E.extract("changed")),
        "chain": (ChainedExtractor, E.identity(), E.extract("changed")),
        "aggregate": (CompositeAggregator, A.count(), A.sum(E.identity())),
        "processor": (lambda items: CompositeProcessor(*items), P.nop(), P.conditional_remove(F.always())),
        "comparator": (ChainedComparator, SafeComparator(), SafeComparator("changed")),
    }
    build, child, replacement = builders[kind]
    source = [child]
    original = build(source)
    before = codec.serialize_control(original)
    source[0] = replacement
    derived = build(source)
    source.clear()
    assert codec.serialize_control(original) == before
    assert codec.serialize_control(derived) != before


def test_children_and_nested_argument_values_remain_shared() -> None:
    child = F.equals("score", 7)
    source = [child]
    predicate = AllFilter(source)
    assert predicate.filters is not source and predicate.filters[0] is child
    child.value = 42
    assert predicate.filters[0].value == 42
    value: dict[str, int] = {"a": 1}
    arguments: list[Any] = [value, None, False, 0, ""]
    controls = [
        (UniversalExtractor("method()", arguments), "params"),
        (MethodInvocationProcessor("method", False, arguments), "args"),
        (ScriptProcessor("script", "js", arguments), "args"),
        (ScriptAggregator("js", "script", 0, *arguments), "args"),
    ]
    arguments.clear()
    value["a"] = 2
    for control, field in controls:
        assert getattr(control, field) == [{"a": 2}, None, False, 0, ""]
        assert getattr(control, field)[0] is value


def test_empty_controls_and_optional_parameters_keep_their_meaning() -> None:
    for cls, field in ((AllFilter, "filters"), (AnyFilter, "filters"), (CompositeAggregator, "aggregators")):
        source: list[Any] = []
        control = cls(source)
        assert getattr(control, field) == []
        assert getattr(control, field) is not source
    assert UniversalExtractor("name").params is None
    params: list[Any] = []
    extractor = UniversalExtractor("name", params)
    params.append("changed")
    assert extractor.params == []


@pytest.mark.parametrize("native", [False, True])
def test_restricted_query_keys_already_own_their_sequence(native: bool) -> None:
    codec: Serializer = PofSerializer() if native else JSONSerializer()
    keys = ["a"]
    control = F.for_keys(F.always(), keys)
    before = codec.serialize_control(control, query=True)
    keys.append("b")
    assert codec.serialize_control(control, query=True) == before
