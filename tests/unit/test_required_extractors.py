# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from coherence import Extractors as E
from coherence import Filters as F
from coherence import Processors as P
from coherence import pof
from coherence.client import NamedCacheClient, NamedCacheClientV1
from coherence.extractor import UniversalUpdater
from coherence.serialization import JSONSerializer, PofSerializer, Serializer
from tests.unit.test_near_invalidation import options, session
from tests.unit.test_pof_controls import factories


@pytest.mark.parametrize("codec", [JSONSerializer(), PofSerializer()])
def test_extraction_controls(codec: Serializer) -> None:
    for req in factories(codec):
        assert req.invoke_request("one", P.extract(None))
        valid = E.conditional(F.always(), E.identity())
        assert req.add_index_request(valid, True, None)
        assert req.remove_index_request(valid)
        broken: Any = P.extract()
        nested: Any = E.extract("a.b")
        nested.extractors[-1] = None
        for wrong in (None, F.always(), P.nop(), UniversalUpdater("v"), nested):
            broken.extractor = wrong
            for op in [broken, P.priority(broken), P.nop().and_then(broken.when(F.always()))]:
                with pytest.raises(ValueError):
                    req.invoke_request("one", op)
                with pytest.raises(ValueError):
                    req.invoke_all_request(op, keys={"one"})
            for build in (req.add_index_request, req.remove_index_request):
                with pytest.raises(ValueError):
                    build(wrong)
        valid.extractor = None
        with pytest.raises(ValueError):
            req.add_index_request(valid)


def test_custom_json_extractor_and_final_alias() -> None:
    custom: Any = {"@class": "example.Fields", "extractor": None}
    for req in factories(JSONSerializer()):
        assert req.add_index_request(custom)
        op: Any = P.extract()
        op.extractor = custom
        assert req.invoke_request("one", op)
        for bad in (
            {"@class": "util.filter.AlwaysFilter"},
            {"@class": "extractor.KeyExtractor", "extractor": None},
            {"@class": "extractor.UniversalExtractor", "name": " "},
            {"@class": "extractor.MultiExtractor", "extractors": [None]},
        ):
            op.extractor = bad
            with pytest.raises(ValueError):
                req.invoke_request("one", op)
            with pytest.raises(ValueError):
                req.remove_index_request(bad)


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [0, 1])
@pytest.mark.parametrize("codec", [JSONSerializer(), PofSerializer()])
async def test_reject_before_dispatch_and_invalidation(version: int, codec: Serializer) -> None:
    owner = session()
    owner.format = codec.format
    handle: Any = (NamedCacheClientV1 if version else NamedCacheClient)("x", owner, codec, options())
    handle._events_manager._send = AsyncMock()
    await handle._post_create()
    send = MagicMock(side_effect=AssertionError("unexpected dispatch"))
    if version:
        handle._stream_handler.send_proxy_request = send
    else:
        handle._client_stub.invoke = handle._client_stub.invokeAll = send
        handle._client_stub.addIndex = handle._client_stub.removeIndex = send
    value = pof.Int32(7) if codec.format == "pof" else 7
    handle._get_remote = AsyncMock(return_value=value)
    try:
        assert await handle.get("one") == value
        broken: Any = P.extract()
        broken.extractor = None
        op = P.conditional_put(F.always(), value).and_then(broken)
        with pytest.raises(ValueError):
            await handle.invoke("one", op)
        with pytest.raises(ValueError):
            await handle.invoke_all(op, keys={"one"})
        with pytest.raises(ValueError):
            await handle.add_index(F.always())
        with pytest.raises(ValueError):
            await handle.remove_index(F.always())
        assert await handle.get("one") == value
        handle._get_remote.assert_awaited_once()
        send.assert_not_called()
    finally:
        await handle.release()
