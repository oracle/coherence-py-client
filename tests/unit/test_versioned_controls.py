# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

import json
from pathlib import Path
from typing import Any

import pytest

from coherence import Filters as F
from coherence import Processors as P
from coherence.cache_service_messages_v1_pb2 import ExecuteRequest
from coherence.serialization import JSONSerializer, PofSerializer, Serializer
from tests.unit.test_pof_controls import factories, unpack


def _json(data: bytes) -> Any:
    def normalize(obj: dict[str, Any]) -> dict[str, Any]:
        if "@class" in obj:
            obj["@class"] = obj["@class"].removeprefix("util.")
            if obj.get("target") == 0:
                del obj["target"]
        return obj

    return json.loads(data[1:], object_hook=normalize)


@pytest.mark.parametrize("codec", [JSONSerializer(), PofSerializer()])
def test_java_empty_operands(codec: Serializer) -> None:
    c = P.conditional_put_all(F.always(), {})
    v = P.versioned_put_all({}, True, True)
    cases: dict[str, Any] = {"conditional": c, "conditionalNever": P.conditional_put_all(F.never(), {})}
    for insert in (False, True):
        for current in (False, True):
            cases[f"versioned{int(insert)}{int(current)}"] = P.versioned_put_all({}, insert, current)
    for name, op in (("conditional", c), ("versioned", v)):
        cases[name + "Composite"] = op.and_then(P.extract())
        cases[name + "Priority"] = P.priority(op)
    first, second = factories(codec)
    path = Path(__file__).parents[1] / "fixtures/pof/EmptyProcessorMapFixtures.tsv"
    for line in path.read_text().splitlines():
        label, j, p = line.split("\t")
        proc = cases.pop(label)
        raw = first.invoke_request("k", proc).processor
        assert unpack(second.invoke_request("k", proc), ExecuteRequest()).agent == raw
        if codec.format == "pof":
            assert raw == bytes.fromhex(p)
        else:
            assert _json(raw) == _json(bytes.fromhex(j))
    assert not cases


@pytest.mark.parametrize("codec", [JSONSerializer(), PofSerializer()])
def test_reject_null_proposals(codec: Serializer) -> None:
    single = P.versioned_put(None, True)
    many = P.versioned_put_all({"bad": None})
    for request in factories(codec):
        for op in (single, many, P.priority(many), P.nop().and_then(single.when(F.always()))):
            with pytest.raises(ValueError, match="Versionable|versioned"):
                request.invoke_request("bad", op)
            with pytest.raises(ValueError, match="Versionable|versioned"):
                request.invoke_all_request(op, keys={"bad"})
        assert request.invoke_request("bad", P.conditional_put(F.always(), None))
        assert request.invoke_request("bad", P.conditional_put_all(F.always(), {"bad": None}))


def test_json_flags_and_final_proposal() -> None:
    codec = JSONSerializer()
    for insert in (True, False):
        for current in (True, False):
            op = P.versioned_put({"@version": 1}, insert, current)
            payload = codec.serialize_control(op)
            assert _json(payload) == {
                "@class": "processor.VersionedPut",
                "value": {"@version": 1},
                "insert": insert,
                "return": current,
            }
    mixed = P.versioned_put_all({"a": {"@version": 1}, "b": None})
    with pytest.raises(ValueError, match="versioned"):
        codec.serialize_control(mixed)
