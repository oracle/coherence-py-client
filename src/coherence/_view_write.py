# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Storage-side decisions and admission of immutable proposed values."""

from __future__ import annotations

import json
import operator
from dataclasses import dataclass
from typing import Any, Callable, Generic, TypeVar

from . import _pof
from . import filter as f
from ._repair import _key_only
from .entry import MapEntry
from .extractor import IdentityExtractor, PofExtractor, UniversalExtractor
from .processor import CompositeProcessor, ConditionalPut, EntryProcessor, Processors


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


def mutation(guard: f.Filter, value: Any = None, *, remove: bool = False, record: bool = False) -> EntryProcessor[Any]:
    # Both conditional mutations return null. Capture the decision first
    # under the same entry lock. Neither step depends on the local image.
    update = Processors.conditional_remove(guard) if remove else Processors.conditional_put(guard, value)
    if record and isinstance(update, ConditionalPut):
        update._view_record = True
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


V = TypeVar("V")


@dataclass(frozen=True, slots=True)
class ViewWriteResult(Generic[V]):
    """The storage decision and prior in-view mapping from one invocation."""

    applied: bool
    was_member: bool
    previous: V | None


def returning(member: f.Filter, action: EntryProcessor[Any]) -> EntryProcessor[Any]:
    # Extract only in-scope values. Presence and null are independent.
    assert isinstance(action, CompositeProcessor)
    return Processors.nop().when(member).and_then(Processors.extract().when(member)).and_then(action)


def outcome(result: Any, *, existing_only: bool) -> ViewWriteResult[Any]:
    if type(result) is not list or len(result) != 3 or (result[0] is not True and result[0] is not None):
        raise ValueError("Invalid prior view membership")
    member = result[0] is True
    applied = decision(result[2])
    if (not member and result[1] is not None) or (member and not applied) or (existing_only and applied != member):
        raise ValueError("Inconsistent guarded write outcome")
    return ViewWriteResult(applied, member, result[1])


_Test = Callable[[Any], bool]


class Proposal:
    """Compile admission separately from the key guard that runs on the member."""

    def __init__(self, predicate: f.Filter, *, pof: bool, record: bool = False):
        self._pof = pof
        self.record = record
        self._types: dict[str | int | None, type] = {}
        keys: list[f.Filter] = []
        tests: list[_Test] = []

        def split(node: f.Filter) -> None:
            if _key_only(node):
                keys.append(node)
            elif isinstance(node, f.ArrayFilter) and type(node) in (f.AllFilter, f.AndFilter, f.BetweenFilter):
                for child in node.filters:
                    split(child)
            else:
                tests.append(self._compile(node))

        split(predicate)
        if not tests:
            raise ValueError("A proposed view requires a value comparison")
        self._tests = tuple(tests)
        self.has_guard = bool(keys)
        self.guard = f.Filters.always()
        for key in keys:
            self.guard = key if type(self.guard) is f.AlwaysFilter else self.guard.And(key)

    def _field(self, extractor: object) -> tuple[str | int | None, type | None]:
        if not self.record and type(extractor) is IdentityExtractor:
            return None, None
        if self.record and self._pof and type(extractor) is PofExtractor:
            indexes = extractor.navigator.indexes
            if (
                len(indexes) == 1
                and extractor.target == "value"
                and extractor.result_type in (str, _pof.Int32, _pof.Int64)
            ):
                return indexes[0], extractor.result_type
        if self.record and not self._pof and type(extractor) is UniversalExtractor:
            name = extractor.name
            if not extractor.params and name.isidentifier() and not name.startswith("_"):
                return name, None
        raise ValueError("Expected identity or a supported direct record property for this proposed view")

    def _scalar(self, value: Any) -> bytes | int:
        if type(value) is str:
            return value.encode("utf-16-be")
        kind = _pof.Int32 if self._pof else int
        if type(value) is kind or (self.record and self._pof and type(value) is _pof.Int64):
            bits = 64 if type(value) is _pof.Int64 else 32
            n = value.value if self._pof else value
            if type(n) is int and -(1 << (bits - 1)) <= n < (1 << (bits - 1)):
                return n
        raise ValueError("Invalid proposed scalar or property type")

    def _compile(self, node: f.Filter) -> _Test:
        if isinstance(node, f.ArrayFilter) and type(node) in (
            f.AllFilter,
            f.AndFilter,
            f.BetweenFilter,
            f.AnyFilter,
            f.OrFilter,
        ):
            children = tuple(self._compile(c) for c in node.filters)
            if not children:
                raise ValueError("Empty proposal comparison group")
            combine = any if type(node) in (f.AnyFilter, f.OrFilter) else all
            return lambda row: combine(c(row) for c in children)
        if not isinstance(node, f.ComparisonFilter) or (
            type(node) not in _COMPARISONS and type(node) is not f.InFilter
        ):
            raise ValueError("Unsupported proposed value test")
        field, kind = self._field(node.extractor)
        operand_values: Any = node.value
        values = tuple(operand_values) if type(node) is f.InFilter else (operand_values,)
        if not values:
            return lambda row: False
        expected = self._types.setdefault(field, kind or type(values[0]))
        if (kind is not None and kind is not expected) or any(type(v) is not expected for v in values):
            raise ValueError("Mixed proposed value types")
        if type(node) is f.InFilter:
            choices = frozenset(self._scalar(v) for v in values)
            return lambda row: row[field] in choices
        compare = _COMPARISONS[type(node)]
        operand = self._scalar(values[0])
        return lambda row: bool(compare(row[field], operand))

    def validate(self, value: Any) -> None:
        if self.record:
            if self._pof:
                if not isinstance(value, _pof.UserType) or value.type_id < 1000:
                    raise ValueError("Expected a registered POF record")
                value = dict(value.properties)
            elif type(value) is not dict or any(name.startswith("@") for name in value):
                raise ValueError("Expected an untagged JSON record")
        else:
            value = {None: value}
        fields = {}
        for field, kind in self._types.items():
            raw = value.get(field)
            if isinstance(raw, _pof.Compact):
                raw = raw.value
                if kind is _pof.Int64 and type(raw) is _pof.Int32:
                    raw = _pof.Int64(raw.value)
            if type(raw) is not kind:
                raise ValueError("Missing or incompatible proposed value")
            fields[field] = self._scalar(raw)
        if not all(test(fields) for test in self._tests):
            raise ValueError("Proposed value does not match the view predicate")

    def validate_packet(self, frame: bytes, *, step: int | None) -> None:
        """Check the actual proposed record after application serialization."""
        if self._pof:
            value: Any = _pof._Reader(frame, framed=True).root()
            if step is not None:
                steps = dict(value.properties)[0].values
                update = steps[step]
                if update.type_id == 90:
                    update = dict(update.properties)[0].values[-1]
                value = dict(update.properties)[1]
        else:
            value = json.loads(frame[1:])
            if step is not None:
                update = value["processors"][step]
                if "processors" in update:
                    update = update["processors"][-1]
                value = update["value"]
        self.validate(value)
