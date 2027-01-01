# Copyright (c) 2027, Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Run against an isolated Coherence service and the installed integration wheel."""

import os
from collections.abc import AsyncIterator
from uuid import uuid4

import pytest
from langchain_core.documents import Document
from langchain_core.embeddings import Embeddings
from langchain_oracle_coherence import CoherenceVectorStore
from langchain_tests.integration_tests.vectorstores import EMBEDDING_SIZE, VectorStoreIntegrationTests

from coherence import NamedMap, Options, Session
from coherence.ai import DocumentChunk


@pytest.fixture
def options() -> Options:
    return Options(address=os.environ["LANGCHAIN_COHERENCE_ADDRESS"], request_timeout_seconds=15)


@pytest.fixture
async def cache(options: Options) -> AsyncIterator[NamedMap[str, DocumentChunk]]:
    session = await Session.create(options)
    try:
        handle = await session.get_map("lc-test-" + uuid4().hex)
        try:
            yield handle
        finally:
            await handle.destroy()
    finally:
        await session.close()


class TestCoherence(VectorStoreIntegrationTests):
    @property
    def has_sync(self) -> bool:
        return False

    @pytest.fixture
    def vectorstore(self, cache: NamedMap[str, DocumentChunk]) -> CoherenceVectorStore:
        return CoherenceVectorStore(cache, self.get_embeddings(), dimensions=EMBEDDING_SIZE)


class Compass(Embeddings):
    vectors = {"east": [3.0, 0.0], "west": [-2.0, 0.0], "north": [0.0, 1.0]}

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [self.vectors[text] for text in texts]

    def embed_query(self, text: str) -> list[float]:
        return self.vectors[text]


async def test_search_and_lifecycle(cache: NamedMap[str, DocumentChunk], options: Options) -> None:
    model = Compass()
    async with CoherenceVectorStore.connect(cache.name, model, dimensions=2, options=options) as store:
        assert await store.asimilarity_search_with_score("east") == []
        assert await store.aadd_texts(
            iter(["north", "west", "east"]),
            [{"topic": "red", "n": 1}, {"topic": "red", "n": 2}, {"topic": "blue", "n": 2}],
            ids=["n", "w", "e"],
        ) == ["n", "w", "e"]
        hits = await store.asimilarity_search_with_score("east")
        assert [(doc.id, distance) for doc, distance in hits] == [("e", 0.0), ("n", 1.0), ("w", 2.0)]
        # Only the farthest document matches both constraints. Filtering must precede top-k.
        docs = await store.asimilarity_search_by_vector([8.0, 0.0], k=1, filter={"topic": "red", "n": 2})
        assert docs == [Document(id="w", page_content="west", metadata={"topic": "red", "n": 2})]
        assert await store.asimilarity_search("north", filter={"topic": "absent"}) == []
        retriever = store.as_retriever(search_type="similarity_score_threshold", search_kwargs={"score_threshold": 0.5})
        assert [doc.id for doc in await retriever.ainvoke("east")] == ["e", "n"]
    # An independent session observes the actual stored values after the owned session closes.
    chunk = await cache.get("e")
    assert isinstance(chunk, DocumentChunk)
    assert chunk.text == "east"
    assert chunk.metadata == {"topic": "blue", "n": 2}
    assert chunk.vector.array == [1.0, 0.0]
    borrowed = await CoherenceVectorStore.afrom_texts(["west"], model, cache=cache, dimensions=2, ids=["e"])
    assert await borrowed.aget_by_ids(["absent", "e", "e"]) == [Document(id="e", page_content="west")]
    assert await borrowed.adelete(["n", "e", "absent"])
    assert await cache.size() == 1
    assert (await cache.get("w")).text == "west"
