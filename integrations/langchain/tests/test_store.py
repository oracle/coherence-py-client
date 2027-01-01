# Copyright (c) 2027, Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Validate before dispatch and leave ambiguous outcomes to the caller."""

import asyncio
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from langchain_core.documents import Document
from langchain_core.embeddings import Embeddings
from langchain_oracle_coherence import CoherenceVectorStore

from coherence.ai import DocumentChunk


@pytest.fixture
def model() -> AsyncMock:
    embedding = AsyncMock(spec=Embeddings)
    embedding.aembed_documents.return_value = [[3.0, 4.0]]
    embedding.aembed_query.return_value = [1.0, 0.0]
    return embedding


async def test_empty_inputs(model: AsyncMock) -> None:
    cache = AsyncMock()
    store = CoherenceVectorStore(cache, model, dimensions=2)
    assert await store.aadd_texts(iter([])) == []
    assert await store.aget_by_ids([]) == []
    assert await store.adelete([])
    with pytest.raises(ValueError, match="Explicit IDs"):
        await store.adelete()
    with pytest.raises(TypeError):
        await store.adelete("abc")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        await store.adelete(["ok", ""])
    assert not cache.mock_calls
    assert not model.mock_calls


async def test_upsert_snapshot_and_caller_ownership(model: AsyncMock) -> None:
    cache = AsyncMock()
    doc = Document(id="original", page_content="sample", metadata={"vector": "user", "page": 1})
    ids = ["override"]

    async def embed(texts: list[str]) -> list[list[float]]:
        doc.metadata["page"] = 2
        ids[0] = "later"
        texts.clear()
        return [[3.0, 4.0]]

    model.aembed_documents.side_effect = embed
    store = CoherenceVectorStore(cache, model, dimensions=2)
    assert await store.aadd_documents([doc], ids=ids) == ["override"]
    chunks = cache.put_all.await_args.args[0]
    assert list(chunks) == ["override"]
    chunk = chunks["override"]
    assert chunk.text == "sample"
    assert chunk.vector.array == [0.6, 0.8]
    assert chunk.metadata == {"vector": "user", "page": 1}
    assert doc.id == "original"
    assert doc.metadata == {"vector": "user", "page": 2}


@pytest.mark.parametrize(
    "kwargs",
    [
        {"ids": []},
        {"ids": ["same", "same"]},
        {"ids": ["valid", ""]},
        {"ids": "ab"},
        {"metadatas": [{}]},
        {"metadatas": [{}, {"path.to": "field"}]},
        {"metadatas": [{}, {"null": None}]},
        {"metadatas": [{}, {"nested": {"n": 1}}]},
        {"metadatas": [{}, {"wide": 2**63}]},
    ],
)
async def test_bad_batch_before_embedding(model: AsyncMock, kwargs: dict[str, Any]) -> None:
    cache = AsyncMock()
    store = CoherenceVectorStore(cache, model, dimensions=2)
    with pytest.raises((ValueError, TypeError)):
        await store.aadd_texts(["first", "second"], **kwargs)
    assert not cache.mock_calls
    assert not model.mock_calls


@pytest.mark.parametrize("bad", [[], [0.0, 0.0], [1.0], [float("inf"), 1.0], [1.0, float("nan")]])
async def test_bad_vectors_fail_before_dispatch(model: AsyncMock, bad: list[float]) -> None:
    cache = AsyncMock()
    store = CoherenceVectorStore(cache, model, dimensions=2)
    model.aembed_documents.return_value = [[1.0, 0.0], bad]
    with pytest.raises(ValueError):
        await store.aadd_texts(["first", "second"])
    with pytest.raises(ValueError):
        await store.asimilarity_search_by_vector(bad)
    model.aembed_documents.return_value = [[1.0, 0.0]]
    with pytest.raises(ValueError, match="one embedding"):
        await store.aadd_texts(["first", "second"])
    assert not cache.mock_calls


@pytest.mark.parametrize(
    "kwargs",
    [
        {"k": 0},
        {"k": True},
        {"k": 2**31},
        {"filter": {}},
        {"filter": {"topic": {"$in": ["red"]}}},
        {"filter": {"topic": None}},
        {"filter": {"name()": "a"}},
        {"filter": {"café": "a"}},
        {"filter": {"x": float("nan")}},
        {"filters": {"topic": "blue"}},
    ],
)
async def test_bad_search_never_widens(model: AsyncMock, kwargs: dict[str, Any]) -> None:
    cache = AsyncMock()
    store = CoherenceVectorStore(cache, model, dimensions=2)
    with pytest.raises((ValueError, TypeError)):
        await store.asimilarity_search("query", **kwargs)
    assert not cache.mock_calls
    assert not model.mock_calls


async def test_failures_propagate_without_replay(model: AsyncMock) -> None:
    cache = AsyncMock()
    store = CoherenceVectorStore(cache, model, dimensions=2)
    model.aembed_documents.side_effect = RuntimeError("embedding")
    with pytest.raises(RuntimeError, match="embedding"):
        await store.aadd_texts(["first"])
    cache.put_all.assert_not_awaited()
    model.aembed_documents.side_effect = None
    cache.put_all.side_effect = TimeoutError("write")
    with pytest.raises(TimeoutError, match="write"):
        await store.aadd_texts(["first"])
    cache.put_all.assert_awaited_once()
    cache.remove.side_effect = [None, TimeoutError("delete")]
    with pytest.raises(TimeoutError, match="delete"):
        await store.adelete(["a", "b", "c"])
    assert cache.remove.await_count == 2
    cache.aggregate.side_effect = RuntimeError("search")
    with pytest.raises(RuntimeError, match="search"):
        await store.asimilarity_search("query")
    cache.aggregate.assert_awaited_once()
    cache.destroy.assert_not_awaited()
    cache.release.assert_not_awaited()


async def test_invalid_replies_do_not_expose_partial_or_misidentified_documents(model: AsyncMock) -> None:
    cache = AsyncMock()
    store = CoherenceVectorStore(cache, model, dimensions=2)
    hit = SimpleNamespace(key="a", value=DocumentChunk("sample"), distance=0.0)
    for reply in [None, [hit, hit], [SimpleNamespace(key="b", value=hit.value, distance=float("nan"))]]:
        cache.aggregate.return_value = reply
        with pytest.raises(ValueError):
            await store.asimilarity_search("query")

    async def rows() -> AsyncIterator[Any]:
        yield hit
        yield SimpleNamespace(key="outside", value=hit.value)

    cache.get_all.return_value = rows()
    with pytest.raises(ValueError, match="Unexpected or duplicate"):
        await store.aget_by_ids(["a", "b"])


@pytest.mark.parametrize("stage", ["acquisition", "body", "cancellation"])
async def test_owned_session_cleanup(model: AsyncMock, stage: str) -> None:
    session = AsyncMock()
    failure = asyncio.CancelledError() if stage == "cancellation" else RuntimeError(stage)
    if stage == "acquisition":
        session.get_map.side_effect = failure
    with patch("langchain_oracle_coherence.vectorstores.Session.create", return_value=session):
        with pytest.raises(type(failure)) as error:
            async with CoherenceVectorStore.connect("docs", model, dimensions=2):
                raise failure
    assert error.value is failure
    session.close.assert_awaited_once()
