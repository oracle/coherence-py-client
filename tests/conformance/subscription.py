# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""S4 event evidence, kept independent from the maintained CacheView."""

import asyncio
from collections import deque
from typing import Any

from coherence import CacheView
from coherence.event import MapListener
from coherence.filter import MapEventFilter

from .values import Failure, Object, entries, integer, lookup, predicate, require, shape, text


class Evidence:
    """A bounded replay window, with an independent sequence per generation."""

    def __init__(self) -> None:
        self.rows: deque[Object] = deque(maxlen=1024)
        self.sequence = 0
        self.changed = asyncio.Event()
        self.error: Exception | None = None

    def append(self, row: Object) -> None:
        self.sequence += 1
        self.rows.append(dict(sequence=self.sequence, **row))
        self.changed.set()

    async def poll(self, cursor: int, wait: int) -> Object:
        require(cursor <= self.sequence, "Cursor is ahead of this generation")
        if cursor == self.sequence and wait and not self.error:
            self.changed.clear()
            # The enclosing command deadline always wins over a longer ordinary poll.
            await self.wait(wait)
        if self.error:
            raise self.error
        require(cursor >= self.sequence - len(self.rows), "Event window expired", "CURSOR_EXPIRED")
        return dict(events=[r for r in self.rows if r["sequence"] > cursor], nextSequence=self.sequence)

    async def wait(self, wait: int) -> None:
        try:
            async with asyncio.timeout(wait / 1000):
                await self.changed.wait()
        except TimeoutError:
            pass


class Subscription:
    def __init__(self, cache: Any, args: Object, pof: bool):
        shape(args, "subscriptionId", "filters", "view")
        self.name = text(args["subscriptionId"])
        require(bool(self.name) and type(args["view"]) is bool, "Invalid subscription")
        self.pof = pof
        self.cache = cache
        self.manager = cache._events_manager
        self.view: CacheView[Any, Any] | None = None
        self.with_view = args["view"]
        self.routes: list[tuple[Any, Any]] = []
        self.generation = 1
        self.history = {1: Evidence()}
        self.held = False
        self.stream_generation = self.manager._generation
        filters = args["filters"]
        require(isinstance(filters, list) and len(filters) in (1, 2), "Expected S3 filters")
        masks = (20, 41) if len(filters) == 2 else (41,)
        self.filters = []
        for mask, spec in zip(masks, filters, strict=True):
            shape(spec, "id", "predicate", "mask", "lite")
            require(
                integer(spec["id"]) == integer(spec["mask"]) == mask and spec["lite"] is (mask == 20),
                "Expected lite 20 before full 41",
            )
            condition = spec["predicate"]
            if len(filters) == 1:
                require(condition == dict(kind="always"), "Expected the Account all-entry filter")
            else:
                require(
                    condition
                    in (
                        dict(kind="greaterThan", threshold=10),
                        dict(kind="greaterThan", threshold=dict(root="Integer", value=10)),
                    ),
                    "Expected the S3 score predicate",
                )
            self.predicate = predicate(condition, pof)
            self.filters.append(MapEventFilter(mask, self.predicate))

    def record(self, mask: int, event: Any) -> None:
        history = self.history[self.generation]
        try:
            require(self.stream_generation == self.manager._generation, "Unexpected stream reset", "INTERRUPTED")
            row = dict(
                subscriptionId=self.name,
                generation=self.generation,
                filterId=mask,
                mask=mask,
                lite=mask == 20,
                type=event.description,
                key=event.key,
            )
            if mask == 41:
                row.update(
                    old=lookup(event.old, event.description != "insert", self.pof),
                    new=lookup(event.new, event.description != "delete", self.pof),
                )
            history.append(row)
        except Exception as exc:
            history.error = exc
            history.changed.set()

    async def start(self) -> Object:
        for selector in self.filters:

            def record(event: Any, mask: int = selector.mask) -> None:
                self.record(mask, event)

            listener = MapListener().on_any(record)
            await self.cache.add_map_listener(listener, selector, lite=selector.mask == 20)
            self.routes.append((listener, selector))
        if self.with_view:
            self.view = await self.cache.view(self.predicate, max_entries=4096, max_bytes=4 * 1024 * 1024)
        self.available()
        return dict(acknowledged=True, generation=self.generation, subscriptions=[self.name], viewReady=self.with_view)

    def available(self) -> None:
        require(
            not self.held
            and self.manager._ready.is_set()
            and self.stream_generation == self.manager._generation
            and (not self.view or self.view.ready),
            "Subscription is unavailable",
            "INTERRUPTED",
        )

    async def invoke(self, op: str, args: Object) -> Object:
        if op == "events":
            shape(args, "subscriptionId", "generation", "afterSequence", optional=("waitMs",))
        else:
            shape(args, "subscriptionId")
        require(args["subscriptionId"] == self.name, "Unknown subscription")
        if op == "events":
            generation = integer(args["generation"], 1)
            require(generation <= self.generation, "Unknown generation")
            require(generation in self.history, "Generation retired", "CURSOR_EXPIRED")
            return await self.history[generation].poll(
                integer(args["afterSequence"], 0), integer(args.get("waitMs", 0), 0)
            )
        if op == "resume":
            require(self.held, "No held interruption")
            require(
                self.manager._paused
                and not self.manager._ready.is_set()
                and self.manager._generation == self.stream_generation + 1,
                "Stream changed during interrupted interval",
                "INTERRUPTED",
            )
            self.generation += 1
            if len(self.history) == 4:
                del self.history[min(self.history)]
            self.history[self.generation] = Evidence()
            self.stream_generation = self.manager._generation
            # One cache stream covers the two filters, the view and the optional front.
            # _reconnect returns only after the manager has replayed retained selectors.
            await self.manager._reconnect()
            await self.manager._wait_ready()
            if self.view:
                await self.view.wait_ready()
            self.held = False
            self.available()
            return dict(state="ready", generation=self.generation, subscriptions=[self.name], viewReady=self.with_view)
        self.available()
        if op == "snapshot":
            if not self.view:
                raise Failure("UNSUPPORTED", "No continuous view requested")
            snapshot = await self.view.snapshot()
            return dict(entries=entries(snapshot, self.pof), generation=self.generation, state="ready")
        if op == "interrupt":
            handler = getattr(self.cache, "_stream_handler", None)
            stream = handler._stream if handler else self.manager._event_stream
            self.manager._disconnect()
            self.held = True
            require(
                stream is not None
                and stream.done()
                and self.manager._paused
                and not self.manager._ready.is_set()
                and self.manager._generation > self.stream_generation
                and (not self.view or not self.view.ready),
                "Stream retirement failed",
                "RPC",
            )
            return dict(generation=self.generation, state="interrupted", reconnectHeld=True)
        require(op == "unsubscribe", "Unknown subscription operation", "UNSUPPORTED")
        if self.view:
            await self.view.close()
        for listener, selector in self.routes:
            await self.cache.remove_map_listener(listener, selector)
        self.routes.clear()
        self.history.clear()
        return dict(acknowledged=True)
