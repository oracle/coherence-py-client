# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Keep the public support table in sync with the client and its request boundaries."""

import csv
import json
from pathlib import Path
from statistics import median
from typing import Any

import pytest

from coherence import Aggregators, EncodedCache, Extractors, Filters, NamedCache, NamedMap, Processors
from coherence.ai import BinaryQuantIndex, FloatVector, HnswIndex, SimilaritySearch
from coherence.filter import PredicateFilter
from coherence.pof import UnsupportedType
from coherence.serialization import PofSerializer, SerializerRegistry
from tests.pof_profile import percentiles
from tests.unit.test_pof_controls import factories

DOCS = Path(__file__).resolve().parents[2] / "docs"


def matrix(name: str) -> dict[str, tuple[str, str]]:
    members: dict[str, tuple[str, str]] = {}
    with (DOCS / "pof-support.csv").open(encoding="utf-8") as source:
        for row in csv.DictReader(source):
            if row["API"] == name:
                for member in row["Members"].split():
                    assert member not in members
                    members[member] = row["v0"], row["v1"]
    return members


@pytest.mark.parametrize("api", [NamedMap, NamedCache, EncodedCache, Filters, Extractors, Processors, Aggregators])
def test_public_surface_has_a_protocol_decision(api: type[Any]) -> None:
    decisions = matrix(api.__name__)
    assert {name for name in vars(api) if not name.startswith("_")} == set(decisions)
    assert all(status in {"Yes", "Wire", "Excluded"} for pair in decisions.values() for status in pair)


def test_serializer_inventory() -> None:
    assert set(matrix("Serializer")) == set(SerializerRegistry.instance().serializers)


def test_latency_uses_nearest_rank_in_microseconds() -> None:
    assert percentiles(list(range(100000, 0, -1000))) == [50, 95, 99]


def test_published_profile_matches_the_recorded_runs() -> None:
    lines = (DOCS / "pof-26.10.jsonl").read_text(encoding="utf-8").splitlines()
    header, *runs = map(json.loads, lines)
    with (DOCS / "pof-results.csv").open(encoding="utf-8") as source:
        rows = list(csv.DictReader(source))
    assert len(rows) == 24
    for row, run in zip(rows, runs, strict=True):
        identity = "v" + str(run["protocol"]), run["mode"], run["operation"]
        assert (row["RPC"], row["Mode"], row["Operation"]) == identity
        assert len(run["rpc_s"]) == len(run["cpu_us"]) == header["repeats"]
        assert float(row["Calls/s"]) == median(run["rpc_s"])
        assert float(row["CPU"]) == median(run["cpu_us"])
        assert [float(row[p]) for p in ("p50", "p95", "p99")] == [round(t, 1) for t in run["latency_us"]]
        assert int(row["Peak B"]) == run["peak_bytes"]
        assert int(row["Blocks"]) == run["net_blocks"]
        assert float(row["Prep"]) == round(run["prepare_us"][0], 2)


def excluded() -> dict[str, dict[str, Any]]:
    always = Filters.always()
    return {
        "Filters": {
            "contains": Filters.contains("tags", "x"),
            "array_contains": Filters.array_contains("tags", "x"),
            "contains_all": Filters.contains_all("tags", {"x"}),
            "array_contains_all": Filters.array_contains_all("tags", {"x"}),
            "contains_any": Filters.contains_any("tags", {"x"}),
            "array_contains_any": Filters.array_contains_any("tags", {"x"}),
            "regex": Filters.regex("name", "A.*"),
            "like": Filters.like("name", "A%"),
        },
        "Processors": {
            "conditional_put": Processors.conditional_put(always, "x"),
            "conditional_put_all": Processors.conditional_put_all(always, {"a": "x"}),
            "conditional_remove": Processors.conditional_remove(always),
            "versioned_put": Processors.versioned_put("x"),
            "versioned_put_all": Processors.versioned_put_all({"a": "x"}),
            "increment": Processors.increment("score", 1),
            "multiply": Processors.multiply("score", 2),
            "update": Processors.update("name", "x"),
            "invoke_accessor": Processors.invoke_accessor("getName"),
            "invoke_mutator": Processors.invoke_mutator("setName", "x"),
            "nop": Processors.nop(),
            "preload": Processors.preload(),
            "touch": Processors.touch(),
            "script": Processors.script("example", "js"),
        },
        "Aggregators": {
            "max": Aggregators.max("score"),
            "min": Aggregators.min("score"),
            "sum": Aggregators.sum("score"),
            "average": Aggregators.average("score"),
            "distinct": Aggregators.distinct("name"),
            "top": Aggregators.top(2),
            "group_by": Aggregators.group_by("name", Aggregators.count()),
            "priority": Aggregators.priority(Aggregators.count()),
            "script": Aggregators.script("js", "example"),
            "record": Aggregators.record(),
            "reduce": Aggregators.reduce("name"),
        },
        "AI": {
            "SimilaritySearch": SimilaritySearch("vector", FloatVector([1.0]), 1),
            "BinaryQuantIndex": BinaryQuantIndex("vector"),
            "HnswIndex": HnswIndex("vector", 1),
        },
    }


@pytest.mark.parametrize("version", [0, 1])
def test_exclusions_fail_during_request_construction(version: int) -> None:
    factory = factories(PofSerializer())[version]
    for family, examples in excluded().items():
        assert set(examples) == {name for name, pair in matrix(family).items() if pair[version] == "Excluded"}
        for name, control in examples.items():
            with pytest.raises(UnsupportedType, match=type(control).__name__):
                if family == "Filters":
                    factory.entries_request(control)
                elif family == "Processors":
                    factory.invoke_request("a", control)
                elif family == "Aggregators" or name == "SimilaritySearch":
                    factory.aggregate_request(control)
                else:
                    factory.remove_index_request(control)


def test_other_unsupported_shapes_are_explicit() -> None:
    for control in (
        PredicateFilter("name", None),
        Extractors.extract("name,score"),
        Processors.extract().when(Filters.always()),
        Processors.extract().and_then(Processors.extract()),
        Aggregators.count().and_then(Aggregators.count()),
    ):
        with pytest.raises(UnsupportedType, match=type(control).__name__):
            PofSerializer().serialize_control(control)
