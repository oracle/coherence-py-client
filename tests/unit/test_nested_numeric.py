# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Check numeric property reads and writes against both Java wire formats."""

import json
from pathlib import Path
from typing import Any

import pytest

from coherence import Processors as P
from coherence import _pof as wire
from coherence.cache_service_messages_v1_pb2 import ExecuteRequest
from coherence.extractor import CompositeUpdater, UniversalExtractor, UniversalUpdater
from coherence.processor import NumberIncrementor, NumberMultiplier
from coherence.serialization import JSONSerializer, PofSerializer
from tests.unit.test_pof_controls import factories, unpack


def _json_fields(data: bytes) -> Any:
    # Java emits full aliases and explicit VALUE targets. Python emits
    # shorter registered aliases and includes optional null fields.
    def normalize(obj: dict[str, Any]) -> dict[str, Any]:
        obj["@class"] = obj["@class"].removeprefix("util.")
        if obj.get("target") == 0:
            del obj["target"]
        for name in ("params", "manipulator"):
            if obj.get(name) is None:
                obj.pop(name, None)
        return obj

    return json.loads(data[1:], object_hook=normalize)


@pytest.mark.parametrize("codec", [JSONSerializer(), PofSerializer()])
def test_java_arithmetic_controls(codec: Any) -> None:
    n = wire.Int32 if codec.format == "pof" else int
    literal: CompositeUpdater[Any, Any] = CompositeUpdater(UniversalExtractor("child.n"), UniversalUpdater("child.n"))
    cases = {
        "increment": P.increment("child.n", n(1)),
        "incrementOld": P.increment("child.n", n(1), True),
        "multiply": P.multiply("child.n", n(3)),
        "multiplyOld": P.multiply("child.n", n(3), True),
        "deepIncrement": P.increment("child.inner.n", n(2)),
        "deepMultiplyOld": P.multiply("child.inner.n", n(2), True),
        "literal": P.increment(literal, n(1)),
        "simple": P.multiply("n", n(3)),
        "wholeOld": P.increment(None, n(1), True),
    }
    v0, v1 = factories(codec)
    vectors = (Path(__file__).parents[1] / "fixtures/pof/NestedNumericFixtures.tsv").read_text()
    for line in vectors.splitlines():
        label, java_json, java_pof = line.split("\t")
        processor = cases.pop(label)
        raw = v0.invoke_request("k", processor).processor
        assert unpack(v1.invoke_request("k", processor), ExecuteRequest()).agent == raw
        if codec.format == "pof":
            assert raw == bytes.fromhex(java_pof)
        else:
            assert _json_fields(raw) == _json_fields(bytes.fromhex(java_json))
    assert not cases


@pytest.mark.parametrize("name", ["", " ", ".", ".n", "child.", "child..n", "child.  .n"])
def test_empty_path_components(name: str) -> None:
    for build in (NumberIncrementor, NumberMultiplier, P.increment, P.multiply):
        with pytest.raises(ValueError, match="property path"):
            build(name, 1)


def test_nested_updaters_share_pof_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    serializer = PofSerializer()
    processor = P.increment("child.n", wire.Int32(1))
    framed = serializer.serialize_control(processor)
    for limit, bound in (("_MAX_BYTES", len(framed) - 2), ("_MAX_VALUES", 9), ("_MAX_DEPTH", 2)):
        with monkeypatch.context() as patch:
            patch.setattr(wire, limit, bound)
            with pytest.raises(wire.LimitError):
                serializer.serialize_control(processor)
    cycle: Any = CompositeUpdater(UniversalExtractor("child"), UniversalUpdater("n"))
    cycle.updater = cycle
    with pytest.raises(wire.LimitError):
        serializer.serialize_control(P.multiply(cycle, wire.Int32(3)))
