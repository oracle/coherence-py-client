# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Persistent, serial S4 v1 test peer. See README.md for the runner contract."""

import argparse
import asyncio
import hashlib
import json
import logging
import math
import os
import re
import subprocess
import sys
from pathlib import Path
from time import monotonic_ns
from typing import Any

import grpc

from coherence import CacheOptions, NearCacheOptions, Options, Session, __version__
from tests.pof_types import Account, new_context, old_context
from tests.unit.pof_manifest import MANIFEST, load_manifest

from .subscription import Subscription
from .values import Failure, Object, decode, encode, entries, integer, long, lookup, predicate, require, shape, text

DEFAULT_MS = 15000
MISSING = object()


async def read(cache: Any, key: str, pof: bool) -> Object:
    result = await cache.get_or_default(key, MISSING)
    return lookup(result, result is not MISSING, pof)


class Peer:
    def __init__(self, address: str, name: str, wire: str, role: str, near: bool = True):
        self.address = address
        self.name = name
        self.wire = wire
        self.pof = wire == "pof"
        self.role = role
        self.near = near
        self.protocol = ""
        self.direct: Any = None
        self.sub: Subscription | None = None
        self.sessions: set[Session] = set()

    async def connect(self, *, editor: bool = False, near: bool = False) -> Any:
        context = (old_context() if editor else new_context()) if self.pof else None
        options = Options(address=self.address, ser_format=self.wire, pof_context=context, request_timeout_seconds=120)
        require(options.address == self.address, "Environment changed the requested endpoint")
        # v0 uses the legacy stub directly. v1 must actually negotiate v1.
        session = await Session.create(options) if self.protocol == "v1" else Session(options)
        self.sessions.add(session)
        try:
            require(
                f"v{session._protocol_version}" == self.protocol and session.format == self.wire,
                "Server selected a different protocol",
                "UNSUPPORTED",
            )
            opts = (
                CacheOptions(near_cache_options=NearCacheOptions(mode="invalidate", high_units_memory=1024 * 1024))
                if near
                else None
            )
            return await session.get_cache(self.name, opts)
        except BaseException:
            await self.release(session)
            raise

    async def release(self, session: Session) -> None:
        await session.close()
        self.sessions.discard(session)

    async def close(self) -> None:
        await asyncio.gather(*(self.release(s) for s in tuple(self.sessions)))
        self.direct = None
        self.sub = None

    async def hello(self, args: Object) -> Object:
        shape(args, "contractVersion", "protocol")
        require(self.direct is None, "Already initialized")
        require(
            type(args["contractVersion"]) is int and args["contractVersion"] == 1 and args["protocol"] in ("v0", "v1"),
            "Unsupported contract or protocol",
            "UNSUPPORTED",
        )
        self.protocol = args["protocol"]
        manifest = load_manifest()
        revision = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=Path(__file__).parent, text=True, timeout=3
        ).strip()
        self.direct = await self.connect()
        return dict(
            contractVersion=1,
            protocol=self.protocol,
            format=self.wire,
            role=self.role,
            protocolSelection="direct-v0" if self.protocol == "v0" else "negotiated",
            client=dict(name="python", version=__version__, revision=revision),
            fixture=dict(revision=manifest["revision"], sha256=hashlib.sha256(MANIFEST.read_bytes()).hexdigest()),
            capabilities=dict(
                protocols=["v0", "v1"],
                formats=["json", "pof"],
                view=True,
                nearCache=self.near,
                events=True,
                interrupt=True,
                accountV1Edit=self.pof,
                rawWireEvidence=False,
                ackUidAvailable=False,
                previousPresence="unavailable",
                barriers=[],
            ),
        )

    async def invoke(self, op: str, args: Object) -> Object:
        if op == "close":
            shape(args)
            await self.close()
            return dict(closed=True)
        if op == "hello":
            return await self.hello(args)
        require(self.direct is not None, "Expected hello first")
        if op in ("get", "nearGet"):
            shape(args, "key")
            if op == "get":
                return await read(self.direct, text(args["key"]), self.pof)
            require(self.near, "Near cache disabled", "UNSUPPORTED")
            if self.sub is None:
                raise Failure("INVALID_REQUEST", "Subscribe before nearGet")
            self.sub.available()
            return await read(self.sub.cache, text(args["key"]), self.pof)
        if op in ("put", "remove"):
            shape(args, "key", *(["value"] if op == "put" else []), optional=("preflightPresence",))
            key = text(args["key"])
            value = decode(args.get("value"), self.pof)
            preflight = args.get("preflightPresence", False)
            require(type(preflight) is bool, "Expected boolean preflightPresence")
            present = await self.direct.contains_key(key) if preflight else None
            previous = await (self.direct.put(key, value) if op == "put" else self.direct.remove(key))
            if previous is not None:
                present = True
            return dict(
                previous=lookup(previous, present, self.pof),
                presenceSource="preflight-serialized" if preflight else "unavailable",
            )
        if op == "query":
            shape(args, "predicate")
            rows = await self.direct.entries(filter=predicate(args["predicate"], self.pof))
            return dict(entries=entries([row async for row in rows], self.pof))
        if op == "editAccountV1":
            shape(args, "key", "typeId", "readerVersion", "patch")
            require(
                self.pof and integer(args["typeId"]) == 10002 and integer(args["readerVersion"]) == 1,
                "Expected POF Account v1 editor",
                "UNSUPPORTED",
            )
            shape(args["patch"], "balance")
            balance = long(args["patch"]["balance"])
            key = text(args["key"])
            editor = await self.connect(editor=True)
            try:
                account = await editor.get(key)
                require(isinstance(account, Account), "Expected an existing Account")
                edited = account.with_changes(balance=balance)
                await editor.put(key, edited)
                return dict(value=encode(edited, True), dataVersion=edited.data_version)
            finally:
                await self.release(editor.session)
        if op == "subscribe":
            require(self.sub is None, "Only one active subscription per peer")
            cache = await self.connect(near=self.near)
            try:
                sub = Subscription(cache, args, self.pof)
                result = await sub.start()
            except BaseException:
                await self.release(cache.session)
                raise
            self.sub = sub
            return result
        require(op in ("interrupt", "resume", "events", "unsubscribe", "snapshot"), "Unknown operation", "UNSUPPORTED")
        if self.sub is None:
            raise Failure("CLOSED", "No active subscription")
        result = await self.sub.invoke(op, args)
        if op == "unsubscribe":
            await self.release(self.sub.cache.session)
            self.sub = None
        return result


def finite(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("Non-finite JSON number")
    return number


async def dispatch(peer: Peer, request: Object) -> Object:
    start = monotonic_ns()
    op = request.get("op")
    try:
        shape(request, "id", "op", "args", optional=("deadlineMs",))
        if not isinstance(op, str) or not isinstance(request["args"], dict):
            raise Failure("INVALID_REQUEST", "Expected op and args")
        budget = integer(request.get("deadlineMs", DEFAULT_MS), 1, 120000)
        if op in ("hello", "close"):
            budget = min(budget, DEFAULT_MS)
        async with asyncio.timeout(budget / 1000):
            result = await peer.invoke(op, request["args"])
        if monotonic_ns() - start >= budget * 1000000:
            raise TimeoutError
        response = dict(ok=True, result=result)
    except Exception as error:
        if isinstance(error, Failure):
            code = error.code
        elif isinstance(error, TimeoutError) or (
            isinstance(error, grpc.aio.AioRpcError) and error.code() == grpc.StatusCode.DEADLINE_EXCEEDED
        ):
            code = "TIMEOUT"
        elif isinstance(error, ConnectionError):
            code = "INTERRUPTED"
        elif isinstance(error, (ValueError, TypeError)):
            code = "INVALID_REQUEST"
        else:
            code = "RPC"
        response = dict(
            ok=False,
            error=dict(code=code, message=str(error)[:512] or code, phase=op if isinstance(op, str) else "request"),
        )
    return dict(response, id=request["id"], ms=(monotonic_ns() - start) // 1000000)


async def serve(peer: Peer) -> int:
    try:
        while True:
            line = await asyncio.to_thread(sys.stdin.buffer.readline, 1048577)
            if not line:
                return 0
            if len(line) > 1048576:
                raise ValueError("Oversized request")
            request = json.loads(line.decode("utf-8"), parse_float=finite, parse_constant=finite)
            if not isinstance(request, dict) or not isinstance(request.get("id"), str) or not request["id"]:
                raise ValueError("Missing request id")
            response = await dispatch(peer, request)
            print(json.dumps(response, allow_nan=False), flush=True)
            if response.get("error", {}).get("code") == "TIMEOUT":
                return 1
            if request.get("op") == "close" and response["ok"]:
                return 0
    finally:
        async with asyncio.timeout(15):
            await peer.close()


if __name__ == "__main__":
    # tests/logging.conf sends client diagnostics to stdout. Reserve it for JSON Lines.
    for handler in logging.getLogger().handlers:
        if isinstance(handler, logging.StreamHandler) and handler.stream is sys.stdout:
            handler.setStream(sys.stderr)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("host")
    parser.add_argument("port", type=int)
    parser.add_argument("cache")
    parser.add_argument("format", choices=("json", "pof"))
    parser.add_argument("role", choices=("writer", "reader", "subscriber"))
    cli = parser.parse_args()
    if not 1 <= cli.port <= 65535 or not re.fullmatch(r"(pof|java)-s4-[\w-]+", cli.cache):
        parser.error("Expected a port and an isolated S4 cache")
    mode = os.getenv("PY_S4_NEAR", "invalidate")
    if mode not in ("invalidate", "off"):
        parser.error("PY_S4_NEAR must be invalidate or off")
    instance = Peer(f"{cli.host}:{cli.port}", cli.cache, cli.format, cli.role, mode == "invalidate")
    try:
        sys.exit(asyncio.run(serve(instance)))
    except Exception as exc:
        print(f"S4 peer: {exc}", file=sys.stderr)
        sys.exit(1)
