# Copyright (c) 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Resolve and negotiate one physical Extend connection under the caller's deadline."""

from __future__ import annotations

import asyncio
import socket
import ssl
import struct

from ._extend import Session
from ._extend_wire import ProtocolError, Redirect
from .serialization import PofSerializer
from .transport import ExtendOptions, _Endpoint


class _DialFailed(ConnectionError):
    """Only failure to establish TCP permits trying the next redirect target."""


async def _tcp(target: _Endpoint) -> socket.socket:
    loop = asyncio.get_running_loop()
    try:
        addresses = await loop.getaddrinfo(target.host, target.port, type=socket.SOCK_STREAM)
    except OSError as error:
        raise _DialFailed("Cannot resolve Extend endpoint") from error
    last: OSError | None = None
    for family, kind, protocol, _, address in addresses:
        sock = socket.socket(family, kind, protocol)
        try:
            sock.setblocking(False)
            await loop.sock_connect(sock, address)
            return sock
        except OSError as error:
            last = error
            sock.close()
        except BaseException:
            sock.close()
            raise
    raise _DialFailed("Cannot connect to Extend endpoint") from last


class Route:
    """The address can change. The selected service, TLS identity and trust stay fixed."""

    def __init__(self, options: ExtendOptions, scope: str):
        self._options = options
        self._service = options._service(scope)
        self._tls = None
        if options.tls is not None:
            tls = options.tls
            context = ssl.create_default_context(cafile=tls.ca_file)
            if tls.cert_file is not None:
                context.load_cert_chain(tls.cert_file, tls.key_file, password=b"")
            self._tls = context

    async def connect(self, codec: PofSerializer, deadline: float, *, factory: type[Session] = Session) -> Session:
        opts = self._options
        target = _Endpoint(opts.host, opts.port)
        async with asyncio.timeout_at(deadline):
            if opts.cluster is not None:
                target = await self._discover(codec, deadline)
            try:
                return await self._open(target, codec, deadline, factory=factory)
            except Redirect as redirect:
                targets = redirect.endpoints
            return await self._redirect(target, targets, codec, deadline, factory)

    async def _discover(self, codec: PofSerializer, deadline: float) -> _Endpoint:
        opts = self._options
        if self._service is None:
            raise ValueError("Missing Extend proxy service")
        directory = await self._open(_Endpoint(opts.host, opts.port, 3), codec, deadline, directory=True)
        try:
            return await directory.discover(self._service)
        finally:
            await directory.close()

    async def _redirect(
        self, source: _Endpoint, targets: list[_Endpoint], codec: PofSerializer, deadline: float, factory: type[Session]
    ) -> Session:
        seen = {source}
        for target in targets:
            self._options._check_endpoint(target)
            if target in seen:
                raise ProtocolError("Extend redirect loop")
            seen.add(target)
        last: _DialFailed | None = None
        for target in targets:
            try:
                return await self._open(target, codec, deadline, redirected=True, factory=factory)
            except Redirect as error:
                raise ProtocolError("Recursive Extend redirect") from error
            except _DialFailed as error:
                last = error
        raise ConnectionError("No available Extend redirect target") from last

    async def _streams(self, target: _Endpoint, directory: bool) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        opts = self._options
        if not directory and opts.plaintext and not target.subport:
            try:
                return await asyncio.open_connection(target.host, target.port)
            except OSError as error:
                raise _DialFailed("Cannot connect to Extend endpoint") from error

        # Write only the multiplexing header on the raw socket. For a secure
        # proxy the stream parser sees exclusively authenticated TLS data.
        sock = await _tcp(target)
        try:
            if target.subport:
                await asyncio.get_running_loop().sock_sendall(sock, struct.pack(">II", 0x5AC1E000, target.subport))
            if directory or opts.plaintext:
                return await asyncio.open_connection(sock=sock)
            if self._tls is None or opts.tls is None:
                raise ValueError("Missing Extend TLS configuration")
            return await asyncio.open_connection(
                sock=sock, ssl=self._tls, server_hostname=opts.tls.server_name, ssl_shutdown_timeout=1.0
            )
        except BaseException:
            sock.close()
            raise

    async def _open(
        self,
        target: _Endpoint,
        codec: PofSerializer,
        deadline: float,
        *,
        factory: type[Session] = Session,
        directory: bool = False,
        redirected: bool = False,
    ) -> Session:
        opts = self._options
        opts._check_endpoint(target)
        reader, writer = await self._streams(target, directory)
        connection = factory(reader, writer, codec)
        try:
            peer = writer.get_extra_info("peername")
            connection.endpoint = str(_Endpoint(peer[0], peer[1], target.subport))
            await connection.negotiate(
                deadline,
                cluster=opts.cluster,
                service="NameService" if directory else self._service,
                directory=directory,
                redirected=redirected,
                identity=None if directory else opts.identity_token,
            )
            return connection
        except BaseException:
            writer.transport.abort()
            raise
