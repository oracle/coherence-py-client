# Copyright (c) 2026, Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Python builders for the shared Java control inputs in ControlFixtures.java."""

from typing import Any

from coherence import Aggregators, Extractors, Filters, Processors
from coherence._pof import Int32, Int64
from coherence.comparator import ExtractorComparator, InverseComparator, SafeComparator
from coherence.filter import MapEventFilter
from coherence.serialization import PofSerializer


def controls() -> dict[str, Any]:
    identity = Extractors.identity()
    gt = Filters.greater(identity, Int32(10))
    lt = Filters.less(identity, Int32(20))
    return {
        "gt": gt,
        "lt": lt,
        "all": Filters.all([gt, lt]),
        "any": Filters.any([gt, lt]),
        "and": gt.And(lt),
        "or": gt.Or(lt),
        "xor": gt.Xor(lt),
        "not": Filters.negate(gt),
        "between": Filters.between(identity, Int32(10), Int32(20), False, False),
        "isnull": Filters.is_none(identity),
        "isnotnull": Filters.is_not_none(identity),
        "forKeys": Filters.for_keys(gt, ["a", "b"]),
        "forKeysEmpty": Filters.for_keys(gt, []),
        "forIntKeys": Filters.for_keys(Filters.always(), [Int32(0), Int32(1), Int32(22)]),
        "in": Filters.is_in(identity, {Int32(1), Int32(2)}),
        "equalsNull": Filters.equals(identity, None),
        "equalsLong": Filters.equals(identity, Int64(7)),
        "equalsFalse": Filters.equals(identity, False),
        "lessOrEqual": Filters.less_equals(identity, Int32(20)),
        "greaterOrEqual": Filters.greater_equals(identity, Int32(10)),
        "notEqual": Filters.not_equals(identity, Int32(10)),
        "mapNoPredicate": MapEventFilter(0x14),
        "never": Filters.never(),
        "present": Filters.present(),
        "universal": Extractors.extract("balance"),
        "chain": Extractors.extract("owner.length()"),
        "count": Aggregators.count(),
        "safe": SafeComparator(),
        "safeLast": SafeComparator(null_first=False),
        "safeExtract": SafeComparator("balance"),
        "extract": Processors.extract("balance"),
        "inverse": InverseComparator("balance"),
        "extractorComparator": ExtractorComparator("balance"),
        "equalsZero": Filters.equals(identity, Int32(0)),
        "identity-extractor": identity,
        "always-filter": Filters.always(),
        "equals-filter": Filters.equals(identity, Int32(7)),
        "universal-extractor": Extractors.extract("getName"),
        "extractor-processor": Processors.extract(),
        "default": MapEventFilter.from_filter(Filters.always()),
        "map-event-remove-always": MapEventFilter.from_mask(0x14),
        "map-event-upsert-always": MapEventFilter.from_mask(0x29),
        "map-event-remove-gt10": MapEventFilter(0x14, gt),
        "map-event-upsert-gt10": MapEventFilter(0x29, gt),
    }


def verify_controls(java: str) -> None:
    expected = dict(line.split() for line in java.splitlines())
    inputs = controls()
    assert inputs.keys() == expected.keys(), expected.keys() ^ inputs.keys()
    serializer = PofSerializer()
    for name, value in inputs.items():
        encoded = serializer.serialize_control(value, query=not isinstance(value, MapEventFilter)).hex()
        assert encoded == expected[name], (name, encoded, expected[name])
    print(f"verified {len(inputs)} POF controls against this CE release")
