# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Compare the actual v0 and v1 query and index fields with the shared Java controls."""

import json
from hashlib import sha256
from pathlib import Path
from typing import Any

import pytest

from coherence import Comparator, Extractors, Filters
from coherence.cache_service_messages_v1_pb2 import IndexRequest, QueryRequest
from coherence.comparator import ChainedComparator, ExtractorComparator, InverseComparator, SafeComparator
from coherence.extractor import ChainedExtractor
from coherence.pof import PofError, UnsupportedType
from coherence.serialization import JSONSerializer, PofSerializer, Serializer
from tests.pof_controls import controls
from tests.unit.test_pof_controls import factories, unpack


def request_bytes(serializer: Serializer, order: Comparator) -> bytes:
    a, b = factories(serializer)
    predicate = Filters.always()
    identity = Extractors.identity()
    first = a.add_index_request(identity, True, order)
    second = unpack(b.add_index_request(identity, True, order), IndexRequest())
    assert first.sorted and second.sorted and second.add
    assert first.comparator == second.comparator
    for method in ("values_request", "entries_request"):
        v0 = getattr(a, method)(predicate, order)
        v1 = unpack(getattr(b, method)(predicate, order), QueryRequest())
        assert v0.comparator == v1.comparator == first.comparator
    return first.comparator


def test_java_comparators() -> None:
    data = (Path(__file__).parents[1] / "fixtures/pof/ComparatorFixtures.hex").read_bytes()
    assert sha256(data).hexdigest() == "b00aa56fcce63b75860096316f7f9f6f4e5d8ef03887ddc7a6defc3d0b304bb5"
    frames = {name: bytes.fromhex(raw) for name, raw in (line.split() for line in data.decode().splitlines())}
    balance = ExtractorComparator(Extractors.extract("balance"))
    owner = ExtractorComparator("owner")
    secondary = InverseComparator(owner)
    parts: list[Comparator] = [balance, secondary]
    chain = ChainedComparator(parts)
    parts.reverse()
    orders: dict[str, Comparator] = {
        "descending": InverseComparator(),
        "safeExtractLast": SafeComparator(balance, null_first=False),
        "nestedProperty": ExtractorComparator("account.balance"),
        "one": ChainedComparator([balance]),
        "chain": chain,
        "chainAscending": ChainedComparator((balance, owner)),
        "inverseChain": InverseComparator(chain),
        "safeChain": SafeComparator(chain),
        "nestedChain": ChainedComparator([SafeComparator(balance), ChainedComparator([secondary])]),
    }
    serializer = PofSerializer()
    assert {name: request_bytes(serializer, order) for name, order in orders.items()} == frames

    # Keep the five original ControlFixtures.java property shortcuts byte-compatible.
    original = controls()
    for name, order in [
        ("safe", SafeComparator()),
        ("safeLast", SafeComparator(null_first=False)),
        ("safeExtract", SafeComparator(balance)),
        ("inverse", InverseComparator(balance)),
        ("extractorComparator", balance),
    ]:
        assert request_bytes(serializer, order) == serializer.serialize_control(original[name])


def test_json_comparators() -> None:
    def metadata_first(obj: dict[str, Any]) -> dict[str, Any]:
        assert next(iter(obj)) == "@class"
        return obj

    def payload(order: Comparator) -> Any:
        return json.loads(request_bytes(JSONSerializer(), order)[1:], object_hook=metadata_first)

    legacy = JSONSerializer().deserialize(b'\x15{"@class":"comparator.SafeComparator","comparator":null}')
    assert isinstance(legacy, SafeComparator) and legacy.nullFirst is True
    assert request_bytes(PofSerializer(), legacy) == request_bytes(PofSerializer(), SafeComparator())
    assert payload(SafeComparator())["nullFirst"] is True
    assert payload(InverseComparator())["comparator"] is None
    chain = ChainedComparator([ExtractorComparator("account.balance"), InverseComparator(property_name="owner")])
    safe = payload(SafeComparator(chain, null_first=False))
    assert safe["@class"] == "comparator.SafeComparator" and safe["nullFirst"] is False
    assert safe["comparator"]["@class"] == "comparator.ChainedComparator"
    left, right = safe["comparator"]["comparators"]
    assert left["@class"] == "comparator.ExtractorComparator"
    assert left["extractor"]["@class"] == "extractor.ChainedExtractor"
    assert [e["name"] for e in left["extractor"]["extractors"]] == ["account", "balance"]
    assert right["@class"] == "comparator.InverseComparator"
    assert right["comparator"]["extractor"]["name"] == "owner"


@pytest.mark.parametrize(
    "invalid", [None, "", "a..b", "a. ", Extractors.key(), Extractors.pof(0), ChainedExtractor([Extractors.key()])]
)
def test_invalid_extractor(invalid: Any) -> None:
    with pytest.raises((ValueError, TypeError)):
        ExtractorComparator(invalid)


@pytest.mark.parametrize("invalid", [None, [], "name", [{}], [SafeComparator(), None]])
def test_invalid_chain(invalid: Any) -> None:
    with pytest.raises((ValueError, TypeError)):
        ChainedComparator(invalid)


def test_invalid_delegates() -> None:
    with pytest.raises(TypeError, match="comparator"):
        InverseComparator(False)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="boolean"):
        SafeComparator(null_first=1)  # type: ignore[arg-type]

    class Unknown(SafeComparator):
        pass

    serializer = PofSerializer()
    with pytest.raises(UnsupportedType, match="Unknown"):
        request_bytes(serializer, ChainedComparator([InverseComparator(Unknown())]))
    with pytest.raises(UnsupportedType, match="parameters"):
        request_bytes(serializer, ExtractorComparator(Extractors.extract("get()", [1])))
    order: Comparator = SafeComparator()
    for _ in range(65):
        order = InverseComparator(order)
    with pytest.raises(PofError, match="depth"):
        request_bytes(serializer, order)
