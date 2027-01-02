# Copyright (c) 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.
"""A capability probe must leave ordinary cache access usable on older peers."""

from uuid import uuid4

from coherence import CapabilityState, Session


async def capability_compatibility(session: Session, peer: Session, service: str) -> None:
    name = service + "-capability-" + uuid4().hex
    cache = await session.get_cache(name)
    other = await peer.get_cache(name)
    ids = (4, 1, 3, 2, 5, 0xFFFFFFFE)
    try:
        await other.put("ordinary", "before")
        rows = await cache.probe_capabilities(*ids)
        assert tuple(r.operation for r in rows) == ids
        assert all(r.serializer == session.format and not hasattr(r, "guard") for r in rows)
        assert rows[-1].effective is CapabilityState.UNKNOWN and not rows[-1].client_supported
        if rows[0].grpc_cache_version != 4:
            assert all(r.effective is CapabilityState.UNKNOWN for r in rows)
        else:
            assert rows[-2].effective is CapabilityState.UNSUPPORTED
        assert await cache.get("ordinary") == "before"
        await cache.put("ordinary", "after")
        assert await other.get("ordinary") == "after"
        print(f"verified capability diagnostics and reuse v{session._protocol_version} {session.format} to {service}")
    finally:
        await other.release()
        await cache.destroy()
