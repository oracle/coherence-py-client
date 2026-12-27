# Copyright (c) 2022, 2026, Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

from __future__ import annotations

from typing import TYPE_CHECKING, Generic, TypeVar

if TYPE_CHECKING:
    from .serialization import Serializer

K = TypeVar("K")
V = TypeVar("V")


class MapEntry(Generic[K, V]):
    """
    A map entry (key-value pair).
    """

    _key_bytes: bytes | None = None
    _value_size: int = 0

    @classmethod
    def _from_wire(cls, serializer: Serializer, key: bytes, value: bytes) -> MapEntry[K, V]:
        entry = cls(serializer.deserialize_key(key), serializer.deserialize(value))
        # A serialized null is a non-empty frame. A missing field cannot establish membership.
        if key and value:
            entry._key_bytes = key
            entry._value_size = len(value)
        return entry

    def __init__(self, key: K, value: V):
        self._key = key
        self._value = value

    @property
    def key(self) -> K:
        return self._key

    @property
    def value(self) -> V:
        return self._value

    def __str__(self) -> str:
        return f"MapEntry(key={self.key}, value={self.value})"
