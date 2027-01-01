# Copyright (c) 2027, Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Async LangChain vector storage on a dedicated Coherence map."""

from __future__ import annotations

import math
import re
from collections.abc import AsyncIterator, Callable, Iterable, Mapping, Sequence
from contextlib import asynccontextmanager
from numbers import Real
from typing import Any, Self
from uuid import uuid4

from langchain_core.documents import Document
from langchain_core.embeddings import Embeddings
from langchain_core.vectorstores import VectorStore

from coherence import NamedMap, Options, Session
from coherence.ai import DocumentChunk, FloatVector, SimilaritySearch
from coherence.filter import Filter, Filters


def _check_options(kwargs: dict[str, Any]) -> None:
    if kwargs:
        raise TypeError(f"Unsupported vector store options: {', '.join(kwargs)}")


def _ids(ids: Sequence[str]) -> list[str]:
    if isinstance(ids, (str, bytes)):
        raise TypeError("Supply a sequence of document IDs")
    keys = list(ids)
    if any(not isinstance(key, str) or not key for key in keys):
        raise ValueError("Document IDs must be nonempty strings")
    return keys


def _metadata(data: Mapping[str, Any]) -> dict[str, Any]:
    # Restrict names to single properties. A path or method would give a
    # different meaning to the same name in a Coherence extractor.
    if not isinstance(data, Mapping):
        raise TypeError("Expected a mapping of metadata fields")
    result = dict(data)
    for key, value in result.items():
        if not isinstance(key, str) or not re.fullmatch(r"[a-zA-Z_]\w*", key, re.ASCII):
            raise ValueError("Metadata names must be simple identifiers")
        if type(value) in (str, bool):
            continue
        if type(value) is int and -(2**63) <= value < 2**63:
            continue
        if type(value) is float and math.isfinite(value):
            continue
        raise ValueError(f"Expected a string, boolean, signed 64-bit integer or finite float for {key}")
    return result


def _predicate(k: int, criteria: Mapping[str, Any] | None) -> Filter | None:
    if type(k) is not int or not 1 <= k < 2**31:
        raise ValueError("k must be a positive 32-bit integer")
    if criteria is None:
        return None
    terms = [Filters.equals(f"metadata.{key}", value) for key, value in _metadata(criteria).items()]
    if not terms:
        raise ValueError("Omit filter for an unrestricted search")
    return terms[0] if len(terms) == 1 else Filters.all(terms)


def _document(key: str, chunk: DocumentChunk) -> Document:
    if not isinstance(key, str) or not key:
        raise ValueError("Expected a nonempty string document ID")
    if not isinstance(chunk, DocumentChunk):
        raise ValueError("Expected a DocumentChunk in the vector store")
    return Document(id=key, page_content=chunk.text, metadata=dict(chunk.metadata))


class CoherenceVectorStore(VectorStore):
    """Async cosine search over a dedicated string-keyed map of DocumentChunk values.

    The constructor borrows a map. Use ``async with CoherenceVectorStore.connect(...)``
    to open and close a dedicated session instead.
    """

    def __init__(self, cache: NamedMap[str, DocumentChunk], embedding: Embeddings, *, dimensions: int) -> None:
        if type(dimensions) is not int or dimensions <= 0:
            raise ValueError("dimensions must be a positive integer")
        self._cache = cache
        self._embedding = embedding
        self._dimensions = dimensions

    @property
    def embeddings(self) -> Embeddings:
        return self._embedding

    @classmethod
    @asynccontextmanager
    async def connect(
        cls, name: str, embedding: Embeddings, *, dimensions: int, options: Options | None = None
    ) -> AsyncIterator[Self]:
        """Close the owned session on exit, leaving stored documents in place."""
        session = await Session.create(options)
        try:
            yield cls(await session.get_map(name), embedding, dimensions=dimensions)
        finally:
            await session.close()

    def _vector(self, values: list[float]) -> FloatVector:
        if len(values) != self._dimensions:
            raise ValueError(f"Expected {self._dimensions} embedding dimensions, received {len(values)}")
        if any(isinstance(v, bool) or not isinstance(v, Real) for v in values):
            raise ValueError("Expected real embedding components")
        norm = math.hypot(*values)
        if not math.isfinite(norm) or norm == 0:
            raise ValueError("Cosine search requires a finite, nonzero vector")
        # Some Embeddings return NumPy scalars. Send JSON numbers on the wire.
        return FloatVector([float(v) / norm for v in values])

    async def aadd_texts(
        self,
        texts: Iterable[str],
        metadatas: list[dict[str, Any]] | None = None,
        *,
        ids: Sequence[str | None] | None = None,
        **kwargs: Any,
    ) -> list[str]:
        """Insert or replace complete documents, generating IDs for missing ones."""
        _check_options(kwargs)
        if isinstance(texts, str):
            raise TypeError("Supply an iterable of documents, not a single string")
        contents = list(texts)
        if any(not isinstance(text, str) for text in contents):
            raise TypeError("All texts must be strings")
        if isinstance(ids, (str, bytes)):
            raise TypeError("Supply a sequence of document IDs")
        count = len(contents)
        supplied = ids if ids is not None else [None] * count
        keys = _ids([str(uuid4()) if key is None else key for key in supplied])
        if len(keys) != count or len(set(keys)) != count:
            raise ValueError("Each text needs a distinct ID")
        metadata = [_metadata(fields) for fields in metadatas] if metadatas is not None else [{} for _ in contents]
        if len(metadata) != count:
            raise ValueError("Expected one metadata mapping per text")
        if not contents:
            return []
        vectors = await self.embeddings.aembed_documents(contents.copy())
        if len(vectors) != count:
            raise ValueError("Expected one embedding per text")
        chunks = {
            key: DocumentChunk(text, fields, self._vector(vector))
            for key, text, fields, vector in zip(keys, contents, metadata, vectors, strict=True)
        }
        await self._cache.put_all(chunks)
        return keys

    @classmethod
    async def afrom_texts(
        cls,
        texts: list[str],
        embedding: Embeddings,
        metadatas: list[dict[str, Any]] | None = None,
        *,
        ids: Sequence[str | None] | None = None,
        **kwargs: Any,
    ) -> Self:
        """Populate a caller-owned map. Pass cache and dimensions as keyword arguments."""
        store = cls(embedding=embedding, **kwargs)
        await store.aadd_texts(texts, metadatas, ids=ids)
        return store

    async def aget_by_ids(self, ids: Sequence[str], /) -> list[Document]:
        """Omit missing documents and return each requested ID at most once."""
        keys = dict.fromkeys(_ids(ids))
        if not keys:
            return []
        found = {}
        async for entry in await self._cache.get_all(set(keys)):
            if entry.key not in keys or entry.key in found:
                raise ValueError("Unexpected or duplicate document ID in get_all response")
            found[entry.key] = _document(entry.key, entry.value)
        return [found[key] for key in keys if key in found]

    async def adelete(self, ids: list[str] | None = None, **kwargs: Any) -> bool:
        """Remove explicit IDs, including already absent IDs. Never clear the map."""
        _check_options(kwargs)
        if ids is None:
            raise ValueError("Explicit IDs are required to delete documents")
        for key in dict.fromkeys(_ids(ids)):
            await self._cache.remove(key)
        return True

    async def _search(self, values: list[float], k: int, predicate: Filter | None) -> list[tuple[Document, float]]:
        search = SimilaritySearch("vector", self._vector(values), k, filter=predicate, brute_force=True)
        hits = await self._cache.aggregate(search)
        if not isinstance(hits, list) or len(hits) > k:
            raise ValueError("Expected at most k similarity results")
        results = []
        seen: set[str] = set()
        for hit in hits:
            if hit.key in seen or not math.isfinite(hit.distance):
                raise ValueError("Duplicate document ID or invalid cosine distance")
            seen.add(hit.key)
            results.append((_document(hit.key, hit.value), hit.distance))
        return results

    async def asimilarity_search_with_score(
        self, query: str, k: int = 4, *, filter: Mapping[str, Any] | None = None, **kwargs: Any
    ) -> list[tuple[Document, float]]:
        """Return documents with raw cosine distance, closest first."""
        _check_options(kwargs)
        predicate = _predicate(k, filter)
        return await self._search(await self.embeddings.aembed_query(query), k, predicate)

    async def asimilarity_search(self, query: str, k: int = 4, **kwargs: Any) -> list[Document]:
        hits = await self.asimilarity_search_with_score(query, k, **kwargs)
        return [doc for doc, _ in hits]

    async def asimilarity_search_by_vector(
        self, embedding: list[float], k: int = 4, *, filter: Mapping[str, Any] | None = None, **kwargs: Any
    ) -> list[Document]:
        _check_options(kwargs)
        hits = await self._search(embedding, k, _predicate(k, filter))
        return [doc for doc, _ in hits]

    def _select_relevance_score_fn(self) -> Callable[[float], float]:
        # Map cosine distances [0, 2] to [1, 0], allowing float32 roundoff.
        return lambda distance: min(1.0, max(0.0, 1.0 - distance / 2.0))

    def similarity_search(self, query: str, k: int = 4, **kwargs: Any) -> list[Document]:
        raise NotImplementedError("Use await store.asimilarity_search(...)")

    @classmethod
    def from_texts(
        cls, texts: list[str], embedding: Embeddings, metadatas: list[dict[str, Any]] | None = None, **kwargs: Any
    ) -> Self:
        raise NotImplementedError("Use await CoherenceVectorStore.afrom_texts(...)")
