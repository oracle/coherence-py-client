# Copyright (c) 2026, Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Compare the gRPC fields to the shared Java PathFixtures controls."""

import json
from hashlib import sha256
from pathlib import Path
from typing import Any

import pytest

from coherence import Extractors, Filters, Processors
from coherence.cache_service_messages_v1_pb2 import ExecuteRequest, IndexRequest, QueryRequest
from coherence.extractor import ChainedExtractor, KeyExtractor, MultiExtractor, PofExtractor, PofUpdater, ValueExtractor
from coherence.pof import Binary, Float32, Float64, Int16, Int32, Int64, Octet
from coherence.serialization import JSONSerializer, PofSerializer
from tests.unit.test_pof_controls import factories, unpack


def test_path_controls_match_java() -> None:
    data = (Path(__file__).parents[1] / "fixtures/pof/PathFixtures.hex").read_bytes()
    assert sha256(data).hexdigest() == "d37ce5bfa4bd81815dfcf21ca850b33d8d6a5d35e8abcabd1f49aabcce590b09"
    frames = {name: bytes.fromhex(raw) for name, raw in (line.split() for line in data.decode().splitlines())}

    field = Extractors.pof
    nested = [0, 1]
    key = Extractors.key()
    owner = field(0, str)
    balance = field(1, Int64)
    key_id = balance.from_key()
    extractors: dict[str, ValueExtractor[Any, Any]] = {
        "zero": field(0),
        "nested": field(nested),
        "owner": owner,
        "short": field(1, Int16),
        "integer": field(1, Int32),
        "long": balance,
        "float": field(1, Float32),
        "double": field(1, Float64),
        "boolean": field(1, bool),
        "octet": field(1, Octet),
        "binary": field(1, Binary),
        "nestedLong": field(nested, Int64),
        "key": key,
        "keyTenant": Extractors.key("tenant"),
        "keyId": key_id,
        "keyZero": Extractors.key(field(0)),
        "keyNested": PofExtractor(nested, Int32, target="key"),
    }
    predicates = {
        "keyFilter": Filters.equals(key, Int64(1)),
        "idFilter": Filters.equals(key_id, Int64(2**53 + 1)),
        "balanceFilter": Filters.greater(balance, Int64(41)),
    }
    processors = {
        "extractKey": Processors.extract(key),
        "extractOwner": Processors.extract(owner),
        "projection": Processors.extract(MultiExtractor([key_id, owner, balance])),
        "updateBalance": Processors.update(PofUpdater(1), Int64(43)),
        "updateNested": Processors.update(PofUpdater(nested), Int64(43)),
        "updateZero": Processors.update(PofUpdater(1), Int32(0)),
        "updateNull": Processors.update(PofUpdater(0), None),
    }
    parts = {
        "pathZero": owner.navigator,
        "pathNested": PofUpdater(nested).navigator,
        "updaterZero": PofUpdater(0),
        "updaterNested": PofUpdater(nested),
    }
    assert frames.keys() == extractors.keys() | predicates.keys() | processors.keys() | parts.keys()
    nested.clear()  # All builders must own the supplied indexes.
    serializer = PofSerializer()
    v0, v1 = factories(serializer)
    for name, component in parts.items():
        assert serializer.serialize_control(component) == frames[name], name
    for name, extractor in extractors.items():
        assert v0.remove_index_request(extractor).extractor == frames[name], name
        assert unpack(v1.remove_index_request(extractor), IndexRequest()).extractor == frames[name], name
    for name, predicate in predicates.items():
        assert v0.keys_request(predicate).filter == frames[name], name
        assert unpack(v1.keys_request(predicate), QueryRequest()).filter == frames[name], name
    for name, processor in processors.items():
        assert v0.invoke_request("a", processor).processor == frames[name], name
        assert unpack(v1.invoke_request("a", processor), ExecuteRequest()).agent == frames[name], name


@pytest.mark.parametrize("path", [None, True, [], [False], ["1"], [1.0], -1, 0x7FFFFFFF, [0] * 65, b"1", "0.1"])
def test_invalid_paths(path: Any) -> None:
    for build in (Extractors.pof, PofUpdater):
        with pytest.raises(ValueError, match="POF"):
            build(path)


def test_path_limits_and_entry_targets() -> None:
    path = (0x7FFFFFFE,) * 64
    serializer = PofSerializer()
    assert serializer.serialize_control(Extractors.pof(path))
    assert serializer.serialize_control(PofUpdater(path))
    invalid_types: list[Any] = [int, float, bytes, "Long", -3, {}, object]
    for hint in invalid_types:
        with pytest.raises(ValueError, match="result type"):
            Extractors.pof(1, hint)
    with pytest.raises(ValueError, match="target"):
        invalid_target: Any = "other"
        PofExtractor(0, target=invalid_target)
    with pytest.raises(ValueError, match="empty"):
        Extractors.key("")
    with pytest.raises(TypeError):
        callback: Any = str.upper
        Extractors.key(callback)

    first = Extractors.pof(0, str)
    assert Extractors.key(first) == first.from_key()
    assert first.target == "value"
    with pytest.raises(ValueError, match="original cache entry"):
        KeyExtractor(first)
    assert Extractors.key(key := Extractors.key()) is key
    assert serializer.serialize_control(ChainedExtractor([first, Extractors.extract("length()")]))
    for entry_only in (first, Extractors.key(), MultiExtractor([first])):
        with pytest.raises(ValueError, match="original cache entry"):
            KeyExtractor(entry_only)
        with pytest.raises(ValueError, match="original cache entry"):
            serializer.serialize_control(ChainedExtractor([Extractors.identity(), entry_only]))


def test_json_key_extractor_and_binary_path_rejection() -> None:
    serializer = JSONSerializer()
    raw = serializer.serialize_control(Extractors.key("tenant"))
    control = json.loads(raw[1:])
    assert control["@class"] == "extractor.KeyExtractor"
    assert control["extractor"]["@class"] == "extractor.UniversalExtractor"
    assert control["extractor"]["name"] == "tenant"
    for factory in factories(serializer):
        with pytest.raises(TypeError, match="POF session"):
            factory.keys_request(Filters.equals(Extractors.key(Extractors.pof(1, Int64)), Int64(42)))
        with pytest.raises(TypeError, match="POF session"):
            factory.invoke_request("a", Processors.update(PofUpdater(1), None))
