# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Compare, rank and group strings on the split storage and proxy fixture."""

from uuid import uuid4

import grpc

from coherence import Aggregators as A
from coherence import Extractors, Filters, Session
from coherence.comparator import ExtractorComparator, InverseComparator
from coherence.pof import Int32

# Exact core JARs used locally and in CI where JSON cannot return the
# list-keyed result from POF storage. New builds must return all labels.
_BINDING = {
    "5b767e790d50e7f08c5a11d4fd189d580dbcd4d9bba12ae45da1f8b384ab6772",
    "d2890a94f374f7708f111aa2d941960ec24d28f109eeb223a159dfdb6d1b37f9",
    "4353be734cad788209355a5f369e5551d5bbb43ec9d02d731791e0258063b403",
    "a74e7c68e78350076a94713cac6751409fb093e4ea03140fd6b73806260a1fc9",
}
_INTERNAL = {
    "4b49c04a88fddb3c5cb55754e79f714e739e10d445b261543e939e570b433ac3",
    "41ef2ad5782ef472db9cce5ba8478415aedba52405477347fa0266c9b603dc8a",
    "fb3532ae13df03777ae1fffa3c2f52af25f18f6c49982b891b3a19a2a8035054",
    "1c973969ab3a469d4aa9d7a4d9a1d6841fb2063ff8766252160f19df6f6fa4cf",
}


def _legacy_error(core: str, version: int, error: Exception) -> bool:
    if core in _BINDING:
        message = "Failed to serialize object of type class java.lang.Object"
        if version == 0:
            message = "com.oracle.coherence.io.json.genson.JsonBindingException: " + message
    elif core in _INTERNAL:
        message = "internal gRPC request failed"
    else:
        return False
    if version == 0:
        return (
            isinstance(error, grpc.aio.AioRpcError)
            and error.code() == grpc.StatusCode.INTERNAL
            and error.details() == message
        )
    return str(error) == message


async def query_options(session: Session, service: str, core: str) -> None:
    cache = await session.get_cache(f"{service}-options-{uuid4().hex}")
    run = cache.aggregate
    word = Extractors.identity()
    length = Extractors.extract("length()")
    n = Int32 if session.format == "pof" else int
    reverse = InverseComparator()
    version = session._protocol_version
    await cache.put_all({"a": "xx", "b": "xx", "c": "x", "d": "zzzz"})
    top = A.top_values_by(word, reverse, 3)
    assert await run(top) == ["x", "xx", "xx"]
    assert await run(top, filter=Filters.never()) == []
    assert await run(A.top_values_by(word, ExtractorComparator(length), 3)) == ["zzzz", "xx", "xx"]
    equal = Extractors.compare(length, length)
    assert await run(A.count(), filter=Filters.equals(equal, n(0))) == n(4)
    compare = Extractors.compare(word, "toUpperCase()", reverse)
    assert await run(A.count(), filter=Filters.less(compare, n(0))) == n(4)
    group = A.group_by_multi(A.count(), word, length)
    try:
        rows = await run(group)
    except Exception as error:
        if session.format != "json" or service != "pof" or not _legacy_error(core, version, error):
            raise
        assert await run(A.count()) == 4
        print(f"verified legacy compound group error and reuse v{version} {core}")
    else:
        assert rows is not None
        assert all(type(k[1]) is n and type(v) is n for k, v in rows)
        assert sorted(rows, key=lambda row: row[0][0]) == [
            (("x", n(1)), n(1)),
            (("xx", n(2)), n(2)),
            (("zzzz", n(4)), n(1)),
        ]
        await cache.clear()
        await cache.put("null", None)
        nullable = A.group_by_multi(A.count(), Extractors.key(), word)
        assert await run(A.priority(nullable)) == [(("null", None), n(1))]
    await cache.destroy()
    print(f"verified query options on v{version} {session.format} to {service}")
