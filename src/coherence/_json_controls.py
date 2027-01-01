# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Check required control slots after JSON field mapping and custom serialization."""

from __future__ import annotations

import json
import re
from typing import Any

# Only follow fields that the server interprets as controls. In particular,
# values, keys, parameters and custom control fields are opaque to this check.
_REQUIRED = {
    "processor.ExtractorProcessor": ("extractor",),
    "extractor.KeyExtractor": ("extractor",),
    "comparator.ExtractorComparator": ("extractor",),
    "processor.ConditionalPut": ("filter",),
    "processor.ConditionalPutAll": ("filter",),
    "processor.ConditionalRemove": ("filter",),
    "processor.ConditionalProcessor": ("filter", "processor"),
    "processor.PriorityProcessor": ("processor",),
    "filter.NotFilter": ("filter",),
    "filter.InKeySetFilter": ("filter",),
    "filter.KeyAssociatedFilter": ("filter",),
    "filter.PartitionedFilter": ("filter",),
    "filter.PriorityFilter": ("filter",),
    "filter.LimitFilter": ("filter",),
    "extractor.ConditionalExtractor": ("filter", "extractor"),
    "extractor.CompositeUpdater": ("extractor", "updater"),
    "aggregator.GroupAggregator": ("aggregator",),
    "aggregator.PriorityAggregator": ("aggregator",),
}
_OPTIONAL_FILTER = {"aggregator.GroupAggregator", "filter.MapEventFilter", "filter.CacheEventFilter"}
# Element kind, minimum and (where fixed) maximum length.
_ARRAYS: dict[str, tuple[str, int, int | None]] = {
    "extractor.ChainedExtractor": ("extractor", 1, None),
    "extractor.MultiExtractor": ("extractor", 1, None),
    "extractor.ComparisonValueExtractor": ("extractor", 2, 2),
    "processor.CompositeProcessor": ("processor", 1, None),
    "aggregator.CompositeAggregator": ("aggregator", 0, None),
    "filter.AllFilter": ("filter", 0, None),
    "filter.AnyFilter": ("filter", 0, None),
    "filter.AndFilter": ("filter", 2, 2),
    "filter.OrFilter": ("filter", 2, 2),
    "filter.XorFilter": ("filter", 2, 2),
    "filter.BetweenFilter": ("filter", 2, 2),
    "comparator.ChainedComparator": ("comparator", 1, None),
}
_EVENTS = {
    "filter.MapEventFilter",
    "filter.CacheEventFilter",
    "filter.ValueChangeEventFilter",
    "filter.MapEventTransformerFilter",
}
_EXTRACTOR_FILTERS = {
    "filter." + name
    for name in (
        "EqualsFilter",
        "NotEqualsFilter",
        "GreaterFilter",
        "GreaterEqualsFilter",
        "LessFilter",
        "LessEqualsFilter",
        "ContainsFilter",
        "ContainsAllFilter",
        "ContainsAnyFilter",
        "InFilter",
        "IsNullFilter",
        "IsNotNullFilter",
        "LikeFilter",
        "RegexFilter",
        "ValueChangeEventFilter",
    )
}
_OPTIONAL_COMPARATORS = {
    "comparator.SafeComparator",
    "comparator.InverseComparator",
    "extractor.ComparisonValueExtractor",
    "aggregator.ComparableMin",
    "aggregator.ComparableMax",
    "aggregator.TopNAggregator",
    "filter.LimitFilter",
}
_KINDS = {"processor", "filter", "aggregator", "extractor", "comparator", "updater", "manipulator", "transformer"}
_MAX_CONTROLS = 100_000
_MAX_DEPTH = 64


def _kind(name: str, expected: str) -> str:
    if name == "NullEntryProcessor":
        return "processor"
    if name == "processor.PropertyManipulator":
        return "manipulator"
    if name == "extractor.CompositeUpdater" and expected == "manipulator":
        return "manipulator"
    if name in ("extractor.CompositeUpdater", "extractor.UniversalUpdater", "extractor.PofUpdater"):
        return "updater"
    return name.partition(".")[0]


def _alias(node: Any, expected: str) -> str:
    alias = node.get("@class") if isinstance(node, dict) else None
    if not isinstance(alias, str) or not alias.strip():
        raise ValueError(f"Invalid JSON {expected} control")
    name = alias.removeprefix("util.")
    kind = _kind(name, expected)
    if expected == "filter" and name in _EVENTS:
        raise ValueError("Event selector requires a standalone listener")
    if expected == "event":
        expected = "filter"
    if expected == "extractor" and kind == "updater":
        raise ValueError("Expected a JSON extractor, got an updater")
    if expected != "root" and kind in _KINDS and kind != expected:
        raise ValueError(f"Invalid JSON {expected} control: {alias}")
    return name


def _numeric_operand(value: Any) -> bool:
    from ._aggregate_result import _Number

    if isinstance(value, _Number):
        return True
    if not isinstance(value, dict):
        return False
    alias = value.get("@class")
    if not isinstance(alias, str) or not alias.strip():
        return False
    if alias not in ("math.BigInt", "math.BigDec"):
        return _kind(alias.removeprefix("util."), "root") not in _KINDS
    number = value.get("value")
    pattern = r"[+-]?[0-9]+" if alias == "math.BigInt" else r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[Ee][+-]?[0-9]+)?"
    return isinstance(number, str) and re.fullmatch(pattern, number) is not None


def _flag(node: dict[str, Any], field: str) -> None:
    if field in node and type(node[field]) is not bool:
        raise ValueError(f"Invalid JSON boolean option: {field}")


def _operation_children(node: dict[str, Any], name: str) -> tuple[tuple[str, str], ...]:
    if name in ("processor.NumberIncrementor", "processor.NumberMultiplier"):
        increment = name == "processor.NumberIncrementor"
        if not _numeric_operand(node.get("increment" if increment else "multiplier")):
            raise ValueError("Invalid JSON numeric operand")
        _flag(node, "postInc" if increment else "postMultiplication")
        return (("manipulator", "manipulator"),) if node.get("manipulator") is not None else ()
    if name == "processor.UpdaterProcessor":
        return (("updater", "updater"),) if node.get("updater") is not None else ()
    if name == "processor.MethodInvocationProcessor":
        method = node.get("methodName")
        if not isinstance(method, str) or not method.strip():
            raise ValueError("Invalid JSON method name")
        if node.get("args") is not None and not isinstance(node["args"], list):
            raise ValueError("Invalid JSON method arguments")
        _flag(node, "mutator")
    if name == "extractor.UniversalUpdater" and (not isinstance(node.get("name"), str) or not node["name"]):
        raise ValueError("Invalid JSON updater name")
    return ()


def _children(node: dict[str, Any], name: str) -> tuple[str, list[Any]]:
    kind, minimum, maximum = _ARRAYS[name]
    values = node.get(kind + "s")
    if not isinstance(values, list) or len(values) < minimum or (maximum is not None and len(values) > maximum):
        raise ValueError(f"Invalid JSON {name} children")
    return kind, values


def _validate_proposals(node: dict[str, Any], name: str) -> None:
    if name == "processor.VersionedPut" and node.get("value") is None:
        raise ValueError("A versioned put requires a non-null proposal")
    if name not in ("processor.VersionedPutAll", "processor.ConditionalPutAll"):
        return
    from ._aggregate_result import _json_frame
    from .serialization import JSONSerializer

    holder = node.get("entries")
    entries = holder.get("entries") if isinstance(holder, dict) else None
    if not isinstance(entries, list):
        raise ValueError("Invalid embedded processor entries")
    seen: set[bytes] = set()
    codec = JSONSerializer()
    for entry in entries:
        if not isinstance(entry, dict) or entry.get("key") is None:
            raise ValueError("Missing embedded processor key")
        if name == "processor.VersionedPutAll" and entry.get("value") is None:
            raise ValueError("A versioned put-all requires non-null proposals")
        identity = codec._key_identity(_json_frame(entry["key"], key=True))
        if identity in seen:
            raise ValueError("Duplicate embedded processor key")
        seen.add(identity)


def _validate_bean(node: dict[str, Any], name: str) -> None:
    if name in ("processor.NumberIncrementor", "processor.NumberMultiplier"):
        manipulator = node.get("manipulator")
        if not isinstance(manipulator, dict):
            return
        node = manipulator
        name = node.get("@class", "")
    if name in ("processor.PropertyManipulator", "util.processor.PropertyManipulator"):
        from .processor import _valid_bean_path

        if not _valid_bean_path(node.get("name")) or type(node.get("useIsPrefix", False)) is not bool:
            raise ValueError("Invalid JavaBean property path or getter prefix")


def validate_control(payload: bytes, *, root: str = "root", query: bool = False) -> None:
    """Validate the exact encoded document without invoking application decoders."""
    from ._aggregate_result import _Number
    from .serialization import _key_object

    pending = [(json.loads(payload, object_pairs_hook=_key_object, parse_int=_Number, parse_float=_Number), root, 0)]
    remaining = _MAX_CONTROLS
    while pending:
        node, expected, depth = pending.pop()
        remaining -= 1
        if depth >= _MAX_DEPTH or remaining < 0:
            raise ValueError("JSON control limit exceeded")
        name = _alias(node, expected)
        if name in (
            "filter.InKeySetFilter",
            "filter.KeyAssociatedFilter",
            "filter.PartitionedFilter",
            "filter.LimitFilter",
        ) and (not query or depth):
            raise ValueError("Restricted query filter must be outermost in a query")
        if name in ("filter.MapEventFilter", "filter.CacheEventFilter"):
            mask = node.get("mask")
            if not isinstance(mask, _Number) or not mask.token.isdecimal() or not 0 < int(mask.token) <= 0x3F:
                raise ValueError("Invalid event mask")
        if name == "filter.CacheEventFilter":
            origin = node.get("syntheticMask")
            if not isinstance(origin, _Number) or origin.token not in ("1", "2", "3"):
                raise ValueError("Invalid cache-event origin mask")
        _validate_proposals(node, name)
        _validate_bean(node, name)
        for field, kind in _operation_children(node, name):
            pending.append((node[field], kind, depth + 1))
        if name in _EXTRACTOR_FILTERS:
            pending.append((node.get("extractor"), "extractor", depth + 1))
        elif name.startswith("aggregator.") and "extractor" in node and node["extractor"] is not None:
            pending.append((node["extractor"], "extractor", depth + 1))
        if name in _OPTIONAL_COMPARATORS and node.get("comparator") is not None:
            pending.append((node["comparator"], "comparator", depth + 1))
        if name == "filter.MapEventTransformerFilter":
            pending.append((node.get("filter"), "event", depth + 1))
            pending.append((node.get("transformer"), "transformer", depth + 1))
        if name == "transformer.ExtractorEventTransformer":
            for field in ("extractorOld", "extractorNew"):
                if node.get(field) is not None:
                    pending.append((node[field], "extractor", depth + 1))
        if name == "extractor.UniversalExtractor":
            prop = node.get("name")
            if not isinstance(prop, str) or not prop.strip():
                raise ValueError("Expected a JSON extractor name")
        for field in _REQUIRED.get(name, ()):
            pending.append((node.get(field), field, depth + 1))
        if name in _OPTIONAL_FILTER and node.get("filter") is not None:
            pending.append((node["filter"], "filter", depth + 1))
        if name in _ARRAYS:
            kind, values = _children(node, name)
            if len(values) + len(pending) > remaining:
                raise ValueError("JSON control limit exceeded")
            pending.extend((value, kind, depth + 1) for value in values)
