# Copyright (c) 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Explicit session transport selection and immutable adapter capabilities."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class Transport(Enum):
    """The provider is fixed for the lifetime of a session."""

    GRPC = "grpc"
    EXTEND = "extend"


@dataclass(frozen=True, slots=True, kw_only=True)
class ExtendOptions:
    """Experimental direct TCP endpoint on 127.0.0.1. Plaintext must be explicitly enabled."""

    port: int
    plaintext: bool

    def __post_init__(self) -> None:
        if type(self.port) is not int or not 1 <= self.port <= 65535:
            raise ValueError("Expected a loopback port between 1 and 65535")
        if self.plaintext is not True:
            raise ValueError("Loopback Extend requires explicit plaintext=True")


@dataclass(frozen=True, slots=True)
class SessionCapabilities:
    """Local cache API support and protocol versions, independent of service readiness.

    Operations describe the adapter, subject to serializer, argument and deployment
    restrictions. An absent version means that the protocol does not apply.
    """

    transport: Transport
    cache_operations: frozenset[str]
    grpc_cache_version: int | None = None
    extend_messaging_version: int | None = None
    extend_cache_service_version: int | None = None
    extend_named_cache_version: int | None = None

    def supports(self, operation: str) -> bool:
        """Check a NamedCache operation by Python method name."""
        return operation in self.cache_operations


_BASIC = frozenset({"get", "lookup", "get_or_default", "contains_key", "put", "remove", "release"})
_GRPC = _BASIC.union(
    {
        "get_all",
        "put_all",
        "put_if_absent",
        "remove_mapping",
        "replace",
        "replace_mapping",
        "contains_entry",
        "contains_value",
        "clear",
        "destroy",
        "truncate",
        "size",
        "is_empty",
        "is_ready",
        "invoke",
        "invoke_all",
        "aggregate",
        "add_index",
        "remove_index",
        "keys",
        "values",
        "entries",
        "entry_pages",
        "key_pages",
        "value_pages",
        "entry_pager",
        "key_pager",
        "value_pager",
        "add_map_listener",
        "remove_map_listener",
        "listen_projected",
        "near",
        "read_bundler",
        "write_bundler",
        "view",
        "projected_view",
        "extracted_view",
        "key_view",
        "writable_view",
        "updating_view",
        "proposed_view",
        "reconcile",
        "entries_ordered",
        "entries_by",
    }
)


def _grpc_capabilities(version: int, pof: bool, closed: bool) -> SessionCapabilities:
    operations = _GRPC
    if pof:
        operations = operations.union({"encoded"})
    if version == 1:
        operations = operations.union({"continuous_aggregation"})
    return SessionCapabilities(Transport.GRPC, frozenset() if closed else operations, grpc_cache_version=version)
