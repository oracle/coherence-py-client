# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Known aggregate contracts survive application JSON serialization."""

import json
from typing import Any
from uuid import uuid4

import jsonpickle.handlers

from coherence import Aggregators as A
from coherence import Extractors, Session, pof
from coherence.aggregator import EntryAggregator
from coherence.serialization import JSONSerializer


class EncodedAggregate(EntryAggregator[Any]):
    def __init__(self, node: Any):
        super().__init__()
        self.node = node


class AggregateHandler(jsonpickle.handlers.BaseHandler):
    def flatten(self, obj: EncodedAggregate, data: Any) -> Any:
        return obj.node


async def aggregate_final(session: Session, service: str) -> None:
    cache: Any = await session.get_cache(f"{service}-aggregate-final-{uuid4().hex}")
    native = session.format == "pof"
    number = pof.Int32 if native else int
    identity = Extractors.identity()
    reduce = A.reduce(identity)
    rows = {"a": number(7), "b": number(42), "nil": None}
    jsonpickle.handlers.register(EncodedAggregate, AggregateHandler)
    try:
        for key, value in rows.items():
            await cache.put(key, value)
        plans = (
            (reduce, rows),
            (A.priority(reduce), rows),
            (reduce.and_then(reduce), [rows, rows]),
            (A.group_by(identity, A.priority(reduce)), {value: {key: value} for key, value in rows.items()}),
            (A.group_by(identity, A.count()), {value: number(1) for value in rows.values()}),
        )
        for control, expected in plans:
            assert await cache.aggregate(control) == expected
            if not native:
                final = JSONSerializer().serialize_control(control)
                custom = EncodedAggregate(json.loads(final[1:]))
                assert JSONSerializer().serialize_control(custom) == final
                assert await cache.aggregate(custom) == expected
        selected = A.count().and_then(A.priority(reduce))
        if not native:
            selected = EncodedAggregate(json.loads(JSONSerializer().serialize_control(selected)[1:]))
        assert await cache.aggregate(selected, keys={"nil"}) == [number(1), {"nil": None}]
        assert await cache.get("a") == number(7)
        assert await cache.size() == 3
        print(f"verified final aggregate v{session._protocol_version} {session.format} to {service}")
    finally:
        jsonpickle.handlers.unregister(EncodedAggregate)
        await cache.release()
