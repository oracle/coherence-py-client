# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Explicit record identity, confined to a single externally framed POF value."""

from dataclasses import dataclass, field

from . import _pof as wire

_IDENTITY, _REFERENCE = -31, -32
PREFIX = wire._MARKER + b"\x5e"  # packed T_IDENTITY


@dataclass(eq=False, frozen=True, slots=True)
class GraphRecord:
    """A data-only application record. Populate fields in increasing index order.

    Reuse the same object for a shared child or a cycle. Equal field contents
    in different objects do not imply a shared identity.
    """

    type_id: int
    version: int = 0
    fields: dict[int, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if type(self.type_id) is not int or not 1000 <= self.type_id < 2**31:
            raise wire.UnsupportedType("Graph identities require application type IDs from 1000 to 2147483647")
        if type(self.version) is not int or not 0 <= self.version < 2**31:
            raise wire.PofError("Expected a nonnegative int32 graph record version")
        if type(self.fields) is not dict:
            raise wire.PofError("Graph fields must be an indexed dictionary")


class GraphWriter(wire._Writer):
    def __init__(self) -> None:
        super().__init__()
        self._ids: dict[GraphRecord, int] = {}

    def write(self, value: object, depth: int = 0) -> None:
        if isinstance(value, wire.UserType):
            raise wire.UnsupportedType("Use GraphRecord for every record in a graph")
        if type(value) is not GraphRecord:
            super().write(value, depth)
            return

        self.consume(depth)
        previous = self._ids.get(value)
        if previous is not None:
            self.packed(_REFERENCE)
            self.packed(previous)
            return

        identity = len(self._ids) + 1
        self._ids[value] = identity
        self.packed(_IDENTITY)
        self.packed(identity)
        self.write_record(value.type_id, value.version, value.fields.items(), depth)


class GraphReader(wire._Reader):
    def __init__(self, data: bytes, *, validate_only: bool = False) -> None:
        super().__init__(data, framed=True)
        if not data.startswith(PREFIX):
            raise wire.UnsupportedType("Expected an identity-wrapped POF graph")
        self._nodes: list[GraphRecord] = []
        self._validate_only = validate_only

    def read_value(self, tag: int, depth: int) -> object:
        if tag == _REFERENCE:
            identity = self.packed()
            if not 1 <= identity <= len(self._nodes):
                raise wire.PofError("Unknown graph reference")
            return self._nodes[identity - 1]
        if tag == _IDENTITY:
            if self.packed() != len(self._nodes) + 1:
                raise wire.PofError("Expected consecutive graph identities starting at 1")
            type_id = self.packed()
            if type_id < 1000:
                raise wire.UnsupportedType("Expected an identity-wrapped application record")
            node = GraphRecord(type_id, self.packed())
            # Declare before descending. Structural validation needs only the
            # declarations, so it never builds a cyclic object graph.
            self._nodes.append(node)
            for index, value, _ in self.properties(depth):
                if not self._validate_only:
                    node.fields[index] = value
            return node
        if tag >= 0:
            raise wire.UnsupportedType("Missing identity for nested POF record")
        return super().read_value(tag, depth)
