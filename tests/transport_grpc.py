# Copyright (c) 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Small installed-client check for the existing disposable gRPC CI clusters."""

import asyncio
import sys
from typing import Any
from uuid import uuid4

from coherence import NamedCache, Options, ReadResult, Session, TlsOptions, Transport, pof


async def check(mode: str, version: int, fmt: str) -> None:
    options = Options() if fmt == "json" else Options(ser_format="pof")
    if mode == "mtls":
        # Same generated test credentials and certificate name as tests.session_options.
        tls = TlsOptions()
        assert tls.ca_cert_path and tls.client_cert_path and tls.client_key_path
        tls.enabled = True
        tls.locked()
        options.tls_options = tls
        options.channel_options = (("grpc.ssl_target_name_override", "Star-Lord"),)
    if mode == "discovery":
        assert options.address == "coherence:///127.0.0.1:7574"
    else:
        assert options.address == "localhost:1408"
    session = await Session.create(options) if version else Session(options)
    try:
        assert session.transport is Transport.GRPC and session.format == fmt
        assert session.capabilities.grpc_cache_version == version
        cache: NamedCache[str, Any] = await session.get_cache("wheel-" + uuid4().hex)
        value = "installed" if fmt == "json" else pof.Int64(9007199254740993)
        assert await cache.lookup("key") == ReadResult(False, None)
        assert await cache.put("key", value) is None
        assert await cache.lookup("key") == ReadResult(True, value)
        assert await cache.remove("key") == value
        await cache.destroy()
        print(f"Verified installed gRPC v{version} {fmt} {mode}")
    finally:
        await session.close()


async def main(mode: str) -> None:
    assert mode in ("discovery", "plaintext", "mtls")
    async with asyncio.timeout(90):
        for version in ((1,) if mode == "discovery" else (0, 1)):
            for fmt in ("json", "pof"):
                await check(mode, version, fmt)


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1]))
