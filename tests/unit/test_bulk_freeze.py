# Copyright (c) 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Application value encoders cannot re-pair a prepared bulk write."""

from typing import Any, Callable

import pytest

from coherence import pof
from coherence.cache_service_messages_v1_pb2 import PutAllRequest
from coherence.serialization import JSONSerializer, PofSerializer, Serializer, proxy
from tests.unit.test_pof_controls import factories, unpack


@proxy("freeze.Value")
class Value:
    def __init__(self, action: Callable[[], None]) -> None:
        self._action = action

    def __getstate__(self) -> dict[str, int]:
        self._action()
        return {"number": 11}


@proxy("freeze.Key")
class Key:
    def __init__(self, number: int, local: int = 0) -> None:
        self.number = number
        self._local = local

    def __hash__(self) -> int:
        return 0

    def __eq__(self, other: object) -> bool:
        return (
            isinstance(other, Key)
            and self.number == other.number
            and getattr(self, "_local", 0) == getattr(other, "_local", 0)
        )


def codec(format: str) -> Serializer:
    if format == "json":
        return JSONSerializer()

    def write_value(writer: pof.PofWriter, value: Value) -> None:
        value._action()
        writer.write_int32(0, 11)

    context = pof.PofContext()
    context.register(10040, Value, read=lambda r: Value(lambda: None), write=write_value)
    context.register(10041, Key, read=lambda r: Key(r.read_int32(0)), write=lambda w, k: w.write_int32(0, k.number))
    return PofSerializer(context)


@pytest.mark.parametrize("version", [0, 1])
@pytest.mark.parametrize("format", ["json", "pof"])
@pytest.mark.parametrize("change", ["none", "replace", "delete", "append", "clear", "reorder", "key"])
def test_original_entries_survive_value_encoding(version: int, format: str, change: str) -> None:
    serializer = codec(format)
    number = int if format == "json" else pof.Int32
    later = Key(7)
    original = serializer.serialize_key(later)
    entries: dict[Any, Any] = {}
    calls: list[str] = []

    def encode() -> None:
        calls.append("value")
        if change == "replace":
            entries[later] = number(99)
        elif change == "delete":
            del entries[later]
            entries["other"] = number(99)
        elif change == "append":
            entries["extra"] = number(99)
        elif change == "clear":
            entries.clear()
        elif change == "reorder":
            del entries[later]
            entries["extra"] = number(99)
            entries[later] = number(31)
        elif change == "key":
            later.number = 99

    entries.update({"first": Value(encode), later: number(7), "null": None})
    request = factories(serializer)[version].put_all_request(entries)
    rows = unpack(request, PutAllRequest()).entries if version else request.entry
    assert [row.key for row in rows] == [serializer.serialize_key("first"), original, serializer.serialize_key("null")]
    assert rows[1].value == serializer.serialize(number(7))
    assert rows[2].value == serializer.serialize(None)
    assert calls == ["value"]


@pytest.mark.parametrize("version", [0, 1])
@pytest.mark.parametrize("format", ["json", "pof"])
def test_original_duplicate_keys_fail_before_values(version: int, format: str) -> None:
    serializer = codec(format)
    first, second = Key(7, 1), Key(7, 2)
    calls: list[str] = []
    entries = {first: Value(lambda: calls.append("encoded")), second: None}
    with pytest.raises(ValueError, match="same POF encoding|Duplicate JSON bulk key"):
        factories(serializer)[version].put_all_request(entries)
    assert calls == []


@pytest.mark.parametrize("version", [0, 1])
@pytest.mark.parametrize("format", ["json", "pof"])
def test_empty_batch_stays_empty(version: int, format: str) -> None:
    request = factories(codec(format))[version].put_all_request({})
    rows = unpack(request, PutAllRequest()).entries if version else request.entry
    assert list(rows) == []
