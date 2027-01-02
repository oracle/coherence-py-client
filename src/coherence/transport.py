# Copyright (c) 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Explicit session transport selection and immutable adapter capabilities."""

from __future__ import annotations

import ipaddress
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import Enum


class KeyAssociation(ABC):
    """Opt in to the same POF partition affinity as a Java KeyAssociation key."""

    @abstractmethod
    def get_associated_key(self) -> object | None:
        """Return a stable routing key, or None to route on the full key."""
        ...


class Transport(Enum):
    """The provider is fixed for the lifetime of a session."""

    GRPC = "grpc"
    EXTEND = "extend"


def _host(host: str) -> str:
    if type(host) is not str or not 1 <= len(host) <= 255 or "%" in host:
        raise ValueError("Expected an IP address or DNS host")
    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        if not all(
            re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", part)
            for part in host.removesuffix(".").split(".")
        ):
            raise ValueError("Invalid Extend host") from None
        return host.lower()


@dataclass(frozen=True, slots=True)
class _Endpoint:
    host: str
    port: int
    subport: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(self, "host", _host(self.host))
        if type(self.port) is not int or not 1 <= self.port <= 65535 or not 0 <= self.subport <= 65535:
            raise ValueError("Invalid Extend port")
        if self.port == 65535 and self.subport:
            raise ValueError("Extend port 65535 cannot carry a subport")

    def __str__(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        suffix = f"/{self.subport}" if self.subport else ""
        return f"{host}:{self.port}{suffix}"


@dataclass(frozen=True, slots=True, kw_only=True)
class ExtendTLS:
    """Verify the proxy against one authority across every route. Paths are PEM files."""

    server_name: str
    ca_file: str | None = None
    cert_file: str | None = None
    key_file: str | None = None

    def __post_init__(self) -> None:
        _host(self.server_name)
        if (self.cert_file is None) != (self.key_file is None):
            raise ValueError("Supply both Extend client certificate and key")
        for path in (self.ca_file, self.cert_file, self.key_file):
            if path is not None and (type(path) is not str or not path):
                raise ValueError("Expected a PEM file path")


def _name(value: str) -> None:
    if type(value) is not str or not value.strip() or value.strip() != value or not value.isprintable():
        raise ValueError("Expected a nonblank Extend name")


@dataclass(frozen=True, slots=True, kw_only=True)
class VerifiedExtendQueue:
    """Reserve a pre-provisioned Java simple queue by name. Verify expiry separately."""

    name: str
    deque: bool = False
    expiry: bool = False

    def __post_init__(self) -> None:
        _name(self.name)
        if type(self.deque) is not bool or type(self.expiry) is not bool:
            raise TypeError("Expected boolean queue options")


@dataclass(frozen=True, slots=True, kw_only=True)
class ExtendOptions:
    """Direct proxy address, or a trusted NameService address when cluster is set."""

    port: int
    host: str = "127.0.0.1"
    plaintext: bool = False
    tls: ExtendTLS | None = None
    cluster: str | None = None
    proxy_service: str | None = None
    identity_token: bytes | None = field(default=None, repr=False)
    verified_queues: tuple[VerifiedExtendQueue, ...] = ()
    verified_topic_seek: bool = False

    def __post_init__(self) -> None:
        if type(self.verified_topic_seek) is not bool:
            raise TypeError("Expected boolean verified_topic_seek")
        if type(self.verified_queues) is not tuple or not all(
            type(q) is VerifiedExtendQueue for q in self.verified_queues
        ):
            raise TypeError("Expected a tuple of VerifiedExtendQueue declarations")
        if len({q.name for q in self.verified_queues}) != len(self.verified_queues):
            raise ValueError("Duplicate Extend queue name")
        if type(self.plaintext) is not bool or self.plaintext != (self.tls is None):
            raise ValueError("Choose explicit plaintext or verified Extend TLS")
        if self.tls is not None and not isinstance(self.tls, ExtendTLS):
            raise TypeError("Expected ExtendTLS")
        self._check_endpoint(_Endpoint(self.host, self.port, 3 if self.cluster is not None else 0))
        if self.cluster is not None:
            _name(self.cluster)
            if self.proxy_service is None:
                raise ValueError("Specify a proxy service for Extend discovery")
        if self.proxy_service is not None:
            _name(self.proxy_service)
            if self.proxy_service.count(":") > 1:
                raise ValueError("Expected at most one proxy scope")
            for part in self.proxy_service.split(":"):
                _name(part)
        token = self.identity_token
        if token is not None and (self.tls is None or type(token) is not bytes or not 1 <= len(token) <= 8 << 20):
            raise ValueError("An Extend identity requires TLS and nonempty bytes up to 8 MiB")

    def _check_endpoint(self, endpoint: _Endpoint) -> None:
        if self.plaintext and not ipaddress.ip_address(endpoint.host).is_loopback:
            raise ValueError("Plaintext Extend requires a numeric loopback address")

    def _service(self, scope: str) -> str | None:
        if scope == "":
            return self.proxy_service
        _name(scope)
        if not self.proxy_service or ":" in self.proxy_service or ":" in scope:
            raise ValueError("Specify a single scope and an unscoped Extend proxy service")
        return f"{scope}:{self.proxy_service}"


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
    extend_endpoint: str | None = None
    extend_generation: int | None = None
    extend_topic_service_version: int | None = None
    extend_named_topic_version: int | None = None

    def supports(self, operation: str) -> bool:
        """Check a NamedCache operation by Python method name."""
        return operation in self.cache_operations


_BASIC = frozenset(
    {"get", "lookup", "get_or_default", "contains_key", "put", "remove", "release", "probe_capabilities"}
)
_COMMON = _BASIC.union(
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
        "size",
        "is_empty",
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
        "entries_ordered",
        "entries_by",
        "reconcile",
        "read_bundler",
        "write_bundler",
        "writable_view",
        "updating_view",
        "proposed_view",
    }
)
_EXTEND = _COMMON.union(
    {
        "encoded",
        "add_map_listener",
        "remove_map_listener",
        "listen_projected",
        "near",
        "view",
        "key_view",
        "projected_view",
        "extracted_view",
        "destroy",
        "truncate",
    }
)
_GRPC = _COMMON.union(
    {
        "destroy",
        "truncate",
        "is_ready",
        "add_map_listener",
        "remove_map_listener",
        "listen_projected",
        "near",
        "view",
        "projected_view",
        "extracted_view",
        "key_view",
    }
)


def _grpc_capabilities(version: int, pof: bool, closed: bool) -> SessionCapabilities:
    operations = _GRPC
    if pof:
        operations = operations.union({"encoded"})
    if version == 1:
        operations = operations.union({"continuous_aggregation", "ordered_pages"})
    return SessionCapabilities(Transport.GRPC, frozenset() if closed else operations, grpc_cache_version=version)
