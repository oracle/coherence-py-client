# Copyright (c) 2022, 2026, Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

from __future__ import annotations

from abc import ABC
from collections.abc import Sequence
from typing import Any

from .extractor import Extractors, ValueExtractor, _require_materialized
from .serialization import proxy


class Comparator(ABC):
    """A server-side ordering for query results or an ordered index."""


def _delegate(order: str | Comparator | None) -> Comparator | None:
    if isinstance(order, str):
        return ExtractorComparator(order)
    if order is not None and not isinstance(order, Comparator):
        raise TypeError("Expected a property name or comparator")
    return order


@proxy("comparator.SafeComparator")
class SafeComparator(Comparator):
    """Compare naturally or delegate to a property or comparator. None sorts first by default."""

    # Older JSON controls omitted the flag for the default order.
    nullFirst = True

    def __init__(self, property_name: str | Comparator | None = None, *, null_first: bool = True) -> None:
        if type(null_first) is not bool:
            raise TypeError("null_first must be a boolean")
        self.comparator = _delegate(property_name)
        self.nullFirst = null_first


@proxy("comparator.InverseComparator")
class InverseComparator(Comparator):
    """Reverse natural order, a property comparison or another comparator."""

    def __init__(self, property_name: str | Comparator | None = None) -> None:
        self.comparator = _delegate(property_name)


@proxy("comparator.ExtractorComparator")
class ExtractorComparator(Comparator):
    """Order by a property, dotted path or extractor that operates on materialized values."""

    def __init__(self, property_name: str | ValueExtractor[Any, Any]) -> None:
        if isinstance(property_name, str):
            if any(not step.strip() for step in property_name.split(".")):
                raise ValueError("Expected a nonempty comparator property path")
            property_name = Extractors.extract(property_name)
        _require_materialized(property_name)
        self.extractor = property_name


@proxy("comparator.ChainedComparator")
class ChainedComparator(Comparator):
    """Apply comparators in sequence, using each subsequent one to break ties."""

    def __init__(self, comparators: Sequence[Comparator]) -> None:
        if not isinstance(comparators, Sequence) or isinstance(comparators, (str, bytes)):
            raise TypeError("Expected a sequence of comparators")
        self.comparators = tuple(comparators)
        if not self.comparators:
            raise ValueError("A comparator chain cannot be empty")
        if not all(isinstance(item, Comparator) for item in self.comparators):
            raise TypeError("Expected a comparator at each position")

    def __getstate__(self) -> dict[str, list[Comparator]]:
        # The JSON proxy expects an array. jsonpickle otherwise tags Python tuples.
        return {"comparators": list(self.comparators)}
