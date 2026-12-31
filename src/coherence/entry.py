# Copyright (c) 2022, 2026, Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

from __future__ import annotations

from typing import TYPE_CHECKING, Callable, Generic, TypeVar

if TYPE_CHECKING:
    from .serialization import Serializer, _BulkKeys

K = TypeVar("K")
V = TypeVar("V")


class MapEntry(Generic[K, V]):
    """
    A map entry (key-value pair).
    """

    _key_bytes: bytes | None = None
    _value_bytes: bytes | None = None

    @classmethod
    def _from_wire(
        cls,
        serializer: Serializer,
        key: bytes,
        value: bytes,
        *,
        retain_value: bool = False,
        keys: _BulkKeys | None = None,
    ) -> MapEntry[K, V]:
        decoded = serializer.deserialize_key(key) if keys is None else keys.decode(key)
        entry = cls(decoded, serializer.deserialize(value))
        # A serialized null is a non-empty frame. A missing field cannot establish membership.
        if key and value:
            entry._key_bytes = key
            if retain_value:
                entry._value_bytes = value
        return entry

    @classmethod
    def _from_result(
        cls,
        serializer: Serializer,
        key: bytes,
        value: bytes,
        *,
        keys: _BulkKeys | None = None,
        decode: Callable[[bytes], V] | None = None,
    ) -> MapEntry[K, V]:
        # The presence of a processor row establishes membership even when
        # Java storage omits the payload for an extracted null.
        decoded = serializer.deserialize_key(key) if keys is None else keys.decode(key)
        entry = cls(decoded, serializer.deserialize_result(value) if decode is None else decode(value))
        entry._key_bytes = key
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
