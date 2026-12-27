# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Typed JSON representations at the S4 process boundary."""

import re
from typing import Any

from coherence import Extractors, Filters, _pof
from coherence.filter import Filter
from tests.pof_types import Account, NewAccount

Object = dict[str, Any]


class Failure(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def require(condition: bool, message: str, code: str = "INVALID_REQUEST") -> None:
    if not condition:
        raise Failure(code, message)


def shape(value: Any, *required: str, optional: tuple[str, ...] = ()) -> None:
    require(
        isinstance(value, dict) and set(required) <= value.keys() <= set(required + optional),
        f"Expected fields {required}, optional {optional}",
    )


def text(value: Any) -> str:
    require(isinstance(value, str), "Expected a string")
    value.encode("utf-8")
    return str(value)


def integer(value: Any, minimum: int = -(2**31), maximum: int = 2**31 - 1) -> int:
    require(type(value) is int and minimum <= value <= maximum, f"Expected integer in [{minimum}, {maximum}]")
    return int(value)


def long(value: Any) -> int:
    require(re.fullmatch(r"-?(0|[1-9][0-9]{0,18})", text(value)) is not None, "Expected decimal Long string")
    return integer(int(value), -(2**63), 2**63 - 1)


def decode(value: Any, pof: bool) -> Any:
    if value is None:
        return None
    if not pof:
        require(type(value) in (str, int, bool, float), "Expected JSON scalar")
        return text(value) if isinstance(value, str) else value
    if isinstance(value, dict) and "typeId" in value:
        shape(value, "typeId", "version", "fields")
        require(
            integer(value["typeId"]) == 10002 and integer(value["version"]) == 2, "Expected Account v2", "UNSUPPORTED"
        )
        fields = value["fields"]
        shape(fields, "owner", "currency", "balance")
        return NewAccount(text(fields["currency"]), long(fields["balance"]), text(fields["owner"]))
    shape(value, "root", "value")
    data = value["value"]
    match value["root"]:
        case "Integer":
            return _pof.Int32(integer(data))
        case "Long":
            return _pof.Int64(long(data))
        case "String":
            return text(data)
        case "Boolean":
            require(type(data) is bool, "Expected Boolean")
            return data
        case _:
            raise Failure("UNSUPPORTED", "Unknown POF root")


def encode(value: Any, pof: bool) -> Any:
    if value is None or not pof:
        return value
    if isinstance(value, (Account, NewAccount)):
        fields = dict(owner=value.owner, balance=str(value.balance))
        if isinstance(value, NewAccount):
            fields["currency"] = value.currency
        return dict(typeId=10002, version=1 if isinstance(value, Account) else 2, fields=fields)
    if isinstance(value, _pof.Int32):
        return dict(root="Integer", value=value.value)
    if isinstance(value, _pof.Int64):
        return dict(root="Long", value=str(value.value))
    if isinstance(value, (str, bool)):
        return dict(root="String" if isinstance(value, str) else "Boolean", value=value)
    raise Failure("UNSUPPORTED", f"Unsupported response type {type(value).__name__}")


def lookup(value: Any, present: bool | None, pof: bool) -> Object:
    if present is False:
        return dict(present=False)
    return dict(present=present, value=encode(value, pof))


def entries(rows: list[Any] | tuple[Any, ...], pof: bool) -> list[Object]:
    ordered = sorted(rows, key=lambda row: text(row.key).encode("utf-8"))
    return [dict(key=row.key, value=encode(row.value, pof)) for row in ordered]


def predicate(spec: Object, pof: bool) -> Filter:
    if spec == dict(kind="always"):
        return Filters.always()
    shape(spec, "kind", "threshold")
    require(spec["kind"] == "greaterThan", "Expected greaterThan", "UNSUPPORTED")
    threshold = spec["threshold"]
    if type(threshold) is int:
        threshold = _pof.Int32(integer(threshold)) if pof else integer(threshold)
    else:
        threshold = decode(threshold, pof)
        require(isinstance(threshold, _pof.Int32), "Expected an Integer threshold")
    return Filters.greater(Extractors.identity(), threshold)
