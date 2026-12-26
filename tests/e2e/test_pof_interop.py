# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Cross-protocol checks on configured CE servers, in both plaintext and mTLS runs."""

from contextlib import AsyncExitStack
from uuid import uuid4

import pytest

from coherence import Session
from coherence import _pof as pof
from tests import session_options


@pytest.mark.asyncio
async def test_scoped_pof_interop() -> None:
    name = f"pof-{uuid4().hex}"
    async with AsyncExitStack() as stack:
        # The direct constructor uses the v0 service without negotiating an upgrade.
        legacy = Session(session_options(scope="interop", ser_format="pof"))
        stack.push_async_callback(legacy.close)
        current = await Session.create(session_options(scope="interop", ser_format="pof"))
        stack.push_async_callback(current.close)
        default = await Session.create(session_options(ser_format="pof"))
        stack.push_async_callback(default.close)
        assert (legacy._protocol_version, current._protocol_version) == (0, 1)

        v0 = await legacy.get_cache(name)
        v1 = await current.get_cache(name)
        unscoped = await default.get_cache(name)
        assert await unscoped.put("a", "default") is None
        value = pof.Int64(2**53 + 1)
        assert await v0.put("a", value) is None
        assert await v1.get("a") == value
        assert await v1.put("a", pof.Int32(42)) == value
        assert await v0.remove("a") == pof.Int32(42)
        assert await v1.get("a") is None
        assert await unscoped.remove("a") == "default"
