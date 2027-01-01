# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Compile a small, deterministic subset of filters for detached view rows."""

from __future__ import annotations

import operator
from typing import Any, Callable

from . import _pof
from . import filter as f
from .extractor import ChainedExtractor, IdentityExtractor, KeyExtractor, UniversalExtractor

_Test = Callable[[Any, Any], bool]
_Field = Callable[[Any, Any], Any]
_Op = Callable[[Any, Any], bool]

_COMPARE: dict[type, _Op] = {
    f.EqualsFilter: operator.eq,
    f.NotEqualsFilter: operator.ne,
    f.IsNoneFilter: operator.eq,
    f.IsNotNoneFilter: operator.ne,
    f.GreaterFilter: operator.gt,
    f.GreaterEqualsFilter: operator.ge,
    f.LessFilter: operator.lt,
    f.LessEqualsFilter: operator.le,
}
_ALL = (f.AllFilter, f.AndFilter, f.BetweenFilter)
_ANY = (f.AnyFilter, f.OrFilter)


def _field(expression: object, charge: Callable[[], None] | None = None) -> _Field:
    use_key = type(expression) is KeyExtractor
    if type(expression) is KeyExtractor:
        expression = expression.extractor
    if type(expression) is IdentityExtractor:
        return lambda key, value: key if use_key else value
    steps = expression.extractors if type(expression) is ChainedExtractor else (expression,)
    if not isinstance(steps, (list, tuple)) or not 1 <= len(steps) <= 64:
        raise ValueError("Local field path must contain 1 to 64 steps")
    names: list[str] = []
    for step in steps:
        if type(step) is not UniversalExtractor or step.params is not None:
            raise ValueError("Expected an identity, key or direct field path")
        name = step.name
        if not isinstance(name, str) or not name.isidentifier() or name.startswith("_"):
            raise ValueError("Expected a public direct field")
        if charge is not None:
            charge()
        names.append(name)
    path = tuple(names)

    def read(key: Any, value: Any) -> Any:
        obj = key if use_key else value
        for name in path:
            if obj is None:
                return None
            # Read stored fields only; never invoke a property getter or a method.
            try:
                fields = obj if type(obj) is dict else vars(obj)
            except TypeError as error:
                raise TypeError("Local field paths require stored fields") from error
            if name not in fields:
                raise ValueError(f"Missing local field {name}")
            obj = fields[name]
        return obj

    return read


def _scalar(value: Any) -> bytes | int:
    if type(value) is bool:
        return value
    if type(value) is str:
        return value.encode("utf-16-be")
    if type(value) in (_pof.Int32, _pof.Int64):
        value = value.value
    if type(value) is int and -(1 << 63) <= value < 1 << 63:
        return value
    raise TypeError("Expected a boolean, string or signed integer for a local comparison")


def local_order(expression: object) -> _Field:
    read = _field(expression)
    kind: type | None = None

    def order(key: Any, value: Any) -> tuple[bool, bytes | int]:
        nonlocal kind
        item = read(key, value)
        if item is None:
            return False, 0
        if kind is None:
            kind = type(item)
        if kind is not type(item):
            raise TypeError("Mixed types in local ordering")
        return True, _scalar(item)

    return order


def _comparison(node: f.ComparisonFilter, charge: Callable[[], None]) -> _Test:
    read = _field(node.extractor, charge)
    target = node.value
    operation = _COMPARE[type(node)]
    if target is None:
        if operation not in (operator.eq, operator.ne):
            raise ValueError("A local ordering bound cannot be null")
        return lambda k, v: (read(k, v) is None) == (operation is operator.eq)
    expected = _scalar(target)
    kind = type(target)

    def test(key: Any, value: Any) -> bool:
        item = read(key, value)
        if item is None:
            return operation is operator.ne
        if type(item) is not kind:
            raise TypeError("Local comparison requires matching scalar types")
        return operation(_scalar(item), expected)

    return test


def _membership(node: f.InFilter, charge: Callable[[], None]) -> _Test:
    read = _field(node.extractor, charge)
    choices: set[bytes | int] = set()
    kind: type | None = None
    operands: Any = node.value
    if type(operands) not in (list, tuple, set, frozenset):
        raise TypeError("Expected a local membership collection")
    for item in operands:
        charge()
        if kind is None:
            kind = type(item)
        if type(item) is not kind:
            raise TypeError("Mixed types in local membership")
        choices.add(_scalar(item))

    def member(key: Any, value: Any) -> bool:
        item = read(key, value)
        if item is None or not choices:
            return False
        if type(item) is not kind:
            raise TypeError("Local membership requires matching scalar types")
        return _scalar(item) in choices

    return member


def local_filter(predicate: f.Filter) -> _Test:
    """Freeze operands and validate all branches, even ones that would short-circuit."""
    remaining = 65536

    def charge() -> None:
        nonlocal remaining
        remaining -= 1
        if remaining < 0:
            raise ValueError("Local predicate size limit exceeded")

    def compile_node(node: f.Filter, depth: int) -> _Test:
        charge()
        if depth > 64:
            raise ValueError("Local predicate nesting limit exceeded")
        kind = type(node)
        if kind in (f.AlwaysFilter, f.NeverFilter):
            return lambda k, v: kind is f.AlwaysFilter
        if type(node) is f.NotFilter:
            child = compile_node(node.filter, depth + 1)
            return lambda k, v: not child(k, v)
        if isinstance(node, f.ArrayFilter) and kind in _ALL + _ANY + (f.XorFilter,):
            children = tuple(compile_node(c, depth + 1) for c in node.filters)
            if kind is f.XorFilter:
                if len(children) != 2:
                    raise ValueError("Expected two local XOR filters")
                return lambda k, v: children[0](k, v) != children[1](k, v)
            combine = all if kind in _ALL else any
            return lambda k, v: combine(c(k, v) for c in children)
        if type(node) is f.InFilter:
            return _membership(node, charge)
        if isinstance(node, f.ComparisonFilter) and kind in _COMPARE:
            return _comparison(node, charge)
        raise ValueError("Unsupported local predicate")

    return compile_node(predicate, 1)
