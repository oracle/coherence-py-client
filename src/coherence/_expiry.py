# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Operator-verified expiry permissions for the live CacheService stream."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import KW_ONLY, dataclass


@dataclass(frozen=True, slots=True)
class VerifiedV1Expiry:
    """Operations verified independently on one running proxy member.

    Use the Java member's 32-byte Coherence UUID as 64 hex digits. The
    UUID identifies the member but cannot prove either operation works.
    """

    proxy_member_uuid: str
    _: KW_ONLY
    bulk: bool = False
    conditional: bool = False

    def __post_init__(self) -> None:
        member = self.proxy_member_uuid
        if not isinstance(member, str) or not re.fullmatch("[a-fA-F0-9]{64}", member) or member == "0" * 64:
            raise ValueError("Expected a nonzero 32-byte proxy member UUID in hexadecimal")
        if type(self.bulk) is not bool or type(self.conditional) is not bool or not (self.bulk or self.conditional):
            raise ValueError("Enable bulk or conditional expiry explicitly with boolean flags")
        object.__setattr__(self, "proxy_member_uuid", member.lower())


def snapshot(members: Sequence[VerifiedV1Expiry] | None) -> tuple[VerifiedV1Expiry, ...]:
    if members is None:
        return ()
    copied = tuple(members)
    if not copied or any(type(entry) is not VerifiedV1Expiry for entry in copied):
        raise ValueError("Expected one or more VerifiedV1Expiry records")
    if len({entry.proxy_member_uuid for entry in copied}) != len(copied):
        raise ValueError("Duplicate expiry proxy member UUID")
    return copied


@dataclass(frozen=True, slots=True)
class CacheServiceInfo:
    """Snapshot of a cache's live stream and local expiry permissions.

    The flags describe client policy. A new stream gets a new snapshot,
    even when the same proxy accepts the replacement connection.
    """

    protocol_version: int
    proxy_member_uuid: str | None
    bulk_expiry: bool
    conditional_expiry: bool

    @classmethod
    def _v1(cls, uuid: bytes, members: Sequence[VerifiedV1Expiry]) -> CacheServiceInfo:
        member = uuid.hex() if len(uuid) == 32 and any(uuid) else None
        permission = next((m for m in members if m.proxy_member_uuid == member), None) if member else None
        return cls(
            1, member, permission is not None and permission.bulk, permission is not None and permission.conditional
        )

    def _require(self, ttl: int, *, bulk: bool) -> None:
        if not (self.bulk_expiry if bulk else self.conditional_expiry):
            operation = "put_all" if bulk else "put_if_absent"
            raise ValueError(f"gRPC v1 {operation} cannot safely apply a nonzero TTL on this unverified proxy")
        if type(ttl) is not int or not -1 <= ttl < 2**31:
            raise ValueError("TTL must be -1, zero or positive signed 32-bit milliseconds")


UNVERIFIED = CacheServiceInfo(1, None, False, False)
