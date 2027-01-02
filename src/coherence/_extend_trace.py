# Copyright (c) 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Explicit W3C trace context for the native Extend cache protocols."""

from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

Trace = tuple[str, str]
_current: ContextVar[Trace | None] = ContextVar("coherence-extend-trace", default=None)
_PARENT = re.compile(r"00-[0-9a-f]{32}-[0-9a-f]{16}-[0-9a-f]{2}")
_KEY = re.compile(r"[a-z][_a-z0-9*/-]{0,255}|[a-z0-9][_a-z0-9*/-]{0,240}@[a-z][_a-z0-9*/-]{0,13}")


def valid(parent: str, state: str) -> bool:
    if not _PARENT.fullmatch(parent) or parent[3:35] == "0" * 32 or parent[36:52] == "0" * 16:
        return False
    if len(state) > 512 or state.count(",") >= 32:
        return False
    seen: set[str] = set()
    for member in state.split(","):
        member = member.strip(" \t")
        if not member:
            continue
        key, _, value = member.partition("=")
        if key in seen or not _KEY.fullmatch(key) or not 1 <= len(value) <= 256:
            return False
        if any(c < " " or c > "~" or c == "=" for c in value):
            return False
        seen.add(key)
    return True


def current() -> Trace | None:
    return _current.get()


@contextmanager
def scope(trace: Trace | None) -> Iterator[None]:
    token = _current.set(trace)
    try:
        yield
    finally:
        _current.reset(token)


@contextmanager
def extend_trace(traceparent: str, tracestate: str = "") -> Iterator[None]:
    """Supply W3C version 00 context to native Extend cache calls in this task.

    Use an empty parent and state to suppress propagation in a nested scope.
    Older negotiated protocols silently omit these optional fields. No spans
    are created and no other metadata is forwarded.
    """
    if type(traceparent) is not str or type(tracestate) is not str:
        raise TypeError("Expected string trace fields")
    if (traceparent or tracestate) and not valid(traceparent, tracestate):
        raise ValueError("Invalid Extend W3C trace context")
    with scope((traceparent, tracestate) if traceparent else None):
        yield
