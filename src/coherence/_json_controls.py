# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Check required control slots after JSON field mapping and custom serialization."""

from __future__ import annotations

import json
from typing import Any

# Only follow fields that the server interprets as controls. In particular,
# values, keys, parameters and custom control fields are opaque to this check.
_REQUIRED = {
    "processor.ExtractorProcessor": ("extractor",),
    "extractor.KeyExtractor": ("extractor",),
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
    "filter.MapEventTransformerFilter": ("filter",),
    "extractor.ConditionalExtractor": ("filter", "extractor"),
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
}
_KINDS = {"processor", "filter", "aggregator", "extractor", "comparator"}
_MAX_CONTROLS = 100_000
_MAX_DEPTH = 64


def _alias(node: Any, expected: str) -> str:
    alias = node.get("@class") if isinstance(node, dict) else None
    if not isinstance(alias, str) or not alias.strip():
        raise ValueError(f"Invalid JSON {expected} control")
    name = alias.removeprefix("util.")
    kind = "processor" if name == "NullEntryProcessor" else name.partition(".")[0]
    if expected != "root" and kind in _KINDS and kind != expected:
        raise ValueError(f"Invalid JSON {expected} control: {alias}")
    if expected == "extractor" and name in (
        "extractor.UniversalUpdater",
        "extractor.CompositeUpdater",
        "extractor.PofUpdater",
    ):
        raise ValueError("Expected a JSON extractor, got an updater")
    return name


def _children(node: dict[str, Any], name: str) -> tuple[str, list[Any]]:
    kind, minimum, maximum = _ARRAYS[name]
    values = node.get(kind + "s")
    if not isinstance(values, list) or len(values) < minimum or (maximum is not None and len(values) > maximum):
        raise ValueError(f"Invalid JSON {name} children")
    return kind, values


def _validate_proposals(node: dict[str, Any], name: str) -> None:
    if name == "processor.VersionedPut" and node.get("value") is None:
        raise ValueError("A versioned put requires a non-null proposal")
    if name == "processor.VersionedPutAll":
        holder = node.get("entries")
        entries = holder.get("entries") if isinstance(holder, dict) else None
        if not isinstance(entries, list) or any(
            not isinstance(entry, dict) or entry.get("value") is None for entry in entries
        ):
            raise ValueError("A versioned put-all requires non-null proposals")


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


def validate_control(payload: bytes, *, root: str = "root") -> None:
    """Validate the exact encoded document without invoking application decoders."""
    pending = [(json.loads(payload), root, 0)]
    remaining = _MAX_CONTROLS
    while pending:
        node, expected, depth = pending.pop()
        remaining -= 1
        if depth >= _MAX_DEPTH or remaining < 0:
            raise ValueError("JSON control limit exceeded")
        name = _alias(node, expected)
        if name in ("filter.MapEventFilter", "filter.CacheEventFilter"):
            mask = node.get("mask")
            if type(mask) is not int or not 0 < mask <= 0x3F:
                raise ValueError("Invalid event mask")
        _validate_proposals(node, name)
        _validate_bean(node, name)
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
