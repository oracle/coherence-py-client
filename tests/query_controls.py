# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Live POF predicates and multi-extraction on the two storage services."""

from typing import Any
from uuid import uuid4

import grpc

from coherence import Extractors, Filters, Processors, Session
from coherence._pof import Int32, Int64
from coherence.filter import Filter
from tests.pof_types import NewAccount


async def query_filters(session: Session, service: str, storage: Any) -> None:
    name = f"{service}-{uuid4().hex}"
    cache = await session.get_cache(name)
    identity = Extractors.identity()

    async def keys(predicate: Filter) -> set[str]:
        return {k async for k in await cache.keys(predicate)}

    items = {"both": [Int32(0), Int64(1), None], "one": [Int64(1)], "int": [Int32(1)], "empty": []}
    operands = {Int32(0), Int64(1)}
    await cache.put_all(items)
    assert await keys(Filters.contains(identity, None)) == {"both"}
    assert await keys(Filters.contains(identity, Int32(1))) == {"int"}
    assert await keys(Filters.contains_all(identity, operands)) == {"both"}
    assert await keys(Filters.contains_any(identity, operands)) == {"one", "both"}
    assert await keys(Filters.contains_all(identity, set())) == set(items)
    assert not await keys(Filters.contains_any(identity, set()))
    await cache.clear()
    # Keep actual Java Object[] distinct from the collections sent by Python.
    assert storage.request(f"arrays {name}", "ARRAYS") == "4"
    assert await keys(Filters.array_contains(identity, Int32(1))) == {"int"}
    assert await keys(Filters.array_contains_all(identity, operands)) == {"both"}
    assert await keys(Filters.array_contains_any(identity, operands)) == {"one", "both"}

    await cache.clear()
    await cache.put_all({"a": "A_0", "b": "Abc", "c": "abc"})
    assert await keys(Filters.like(identity, "a!_%", "!", True)) == {"a"}
    assert await keys(Filters.regex(identity, "A.*").And(Filters.negate(Filters.like(identity, "%c")))) == {"a"}

    await cache.clear()
    await cache.put_all({"a": NewAccount("EUR", 42, "Ada"), "b": NewAccount(None, 0, None)})
    multi = Extractors.extract("owner,balance")
    predicate = Filters.contains(multi, Int64(42)).And(Filters.regex("owner", "A.*"))
    assert await keys(predicate) == {"a"}
    processor = Processors.extract(multi)
    assert await cache.invoke("a", processor) == ["Ada", Int64(42)]
    assert await cache.invoke("missing", processor) == [None, None]
    rows = await cache.invoke_all(processor, keys={"a", "b"})
    assert {e.key: e.value async for e in rows} == {"a": ["Ada", Int64(42)], "b": [None, Int64(0)]}
    # An unknown property on an existing Account must propagate the server error.
    try:
        await cache.invoke("a", Processors.extract("owner,absent"))
    except Exception as error:
        if session._protocol_version == 0:
            assert isinstance(error, grpc.aio.AioRpcError) and error.code() == grpc.StatusCode.INTERNAL
        else:
            assert type(error) is Exception and str(error)
    else:
        raise AssertionError("Unknown Account field was accepted")
    assert await cache.invoke("a", processor) == ["Ada", Int64(42)]
    print(f"verified POF collection, array, text and multi-extractor queries on v{session._protocol_version} {service}")
