# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Storage-side decisions and admission of immutable proposed values."""

from __future__ import annotations

import operator
from typing import Any

from . import _pof
from . import filter as f
from ._repair import _key_only
from .entry import MapEntry
from .extractor import IdentityExtractor
from .processor import EntryProcessor, Processors


class ViewWriteError(RuntimeError):
    """A bulk request failed after admission. An unconfirmed change may have committed.

    For put_all, decisions contains only the confirmed prefix in input order.
    For invoke_all and clear, results contains only rows received before failure.
    A processor row alone does not prove a mutation. Clear rows contain booleans.
    """

    def __init__(self, *, decisions: tuple[bool, ...] = (), results: tuple[MapEntry[Any, Any], ...] = ()):
        super().__init__("View write failed. Unconfirmed mutations may have committed")
        self.decisions = decisions
        self.results = results


def mutation(guard: f.Filter, value: Any = None, *, remove: bool = False) -> EntryProcessor[Any]:
    # Both conditional mutations return null. Capture the decision first
    # under the same entry lock. Neither step depends on the local image.
    update = Processors.conditional_remove(guard) if remove else Processors.conditional_put(guard, value)
    return Processors.nop().when(guard).and_then(update)


def decision(result: Any) -> bool:
    if (
        type(result) is not list
        or len(result) != 2
        or result[1] is not None
        or (result[0] is not True and result[0] is not None)
    ):
        raise ValueError("Invalid guarded write decision")
    return result[0] is True


_COMPARISONS = {
    f.EqualsFilter: operator.eq,
    f.NotEqualsFilter: operator.ne,
    f.LessFilter: operator.lt,
    f.LessEqualsFilter: operator.le,
    f.GreaterFilter: operator.gt,
    f.GreaterEqualsFilter: operator.ge,
}


class Proposal:
    """Separate immutable scalar tests from the guard evaluated on storage."""

    def __init__(self, predicate: f.Filter, *, pof: bool):
        self._integer = _pof.Int32 if pof else int
        self._tests: list[f.ComparisonFilter] = []
        keys: list[f.Filter] = []

        def split(node: f.Filter) -> None:
            if _key_only(node):
                keys.append(node)
            elif isinstance(node, f.ArrayFilter) and type(node) in (f.AllFilter, f.AndFilter, f.BetweenFilter):
                for child in node.filters:
                    split(child)
            elif (
                isinstance(node, f.ComparisonFilter)
                and type(node) in _COMPARISONS
                and type(node.extractor) is IdentityExtractor
            ):
                self._scalar(node.value)
                if self._tests and type(node.value) is not type(self._tests[0].value):
                    raise ValueError("Mixed proposed value types")
                self._tests.append(node)
            else:
                raise ValueError("Expected identity comparisons joined by AND with optional key predicates")

        split(predicate)
        if not self._tests:
            raise ValueError("A proposed view requires a value comparison")
        self.guard = f.Filters.always()
        for key in keys:
            self.guard = key if type(self.guard) is f.AlwaysFilter else self.guard.And(key)

    def _scalar(self, value: Any) -> Any:
        if type(value) is str:
            # Java String.compareTo orders unsigned UTF-16 code units.
            return value.encode("utf-16-be")
        if type(value) is self._integer:
            n = value if type(value) is int else value.value
            if type(n) is int and -(2**31) <= n < 2**31:
                return n
        raise ValueError("A proposed value must be a string or signed 32-bit integer")

    def validate(self, value: Any) -> None:
        scalar = self._scalar(value)
        if type(value) is not type(self._tests[0].value) or not all(
            _COMPARISONS[type(test)](scalar, self._scalar(test.value)) for test in self._tests
        ):
            raise ValueError("Proposed value is outside the view predicate")
