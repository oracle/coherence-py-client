# Oracle Coherence vector store for LangChain

`CoherenceVectorStore` implements the async LangChain `VectorStore` interface.
It stores text, metadata and embeddings in Coherence and runs filtered cosine
searches on the server. Supply your own LangChain `Embeddings` model.

## Install from source

From the root of a checkout containing this integration, use a fresh Python
3.11 or 3.12 environment.

```sh
python -m venv .venv
. .venv/bin/activate
python -m pip install ./integrations/langchain
```

This builds **langchain-oracle-coherence** independently of the client.
The separate [langchain-coherence](https://pypi.org/project/langchain-coherence/)
distribution has a different import path and storage layout. This package does
not read that format. Use a dedicated map and re-embed source documents when
changing formats or embedding models.

The package requires the published `coherence-client==2.0.4` wheel and
`langchain-core>=1.4.7,<2`. The client's NumPy pin limits wheel installs to
Python 3.12 or earlier. The standalone CI suite exercises the minimum and
latest compatible core versions with Coherence CE 26.10, JSON and gRPC.
Other server versions and POF are outside this test matrix.

## Try it locally

Use an existing vector-capable Coherence CE 26.10 cluster or start a disposable
single member. Wait for the gRPC proxy to listen on port 1408.

```sh
docker run --rm -p 127.0.0.1:1408:1408 phx.ocir.io/odx-stateservice/coherence-ce:26.10
```

The example uses deterministic test embeddings so it needs no model downloads
or provider credentials. For semantic search, replace the model and set
`dimensions` to its output width.

```python
import asyncio
from uuid import uuid4

from langchain_core.documents import Document
from langchain_core.embeddings import DeterministicFakeEmbedding
from langchain_oracle_coherence import CoherenceVectorStore


async def main():
    model = DeterministicFakeEmbedding(size=8)
    async with CoherenceVectorStore.connect("demo-" + uuid4().hex, model, dimensions=8) as store:
        ids = await store.aadd_documents([
            Document(id="tea", page_content="Green tea", metadata={"type": "drink"}),
            Document(id="pear", page_content="Pear", metadata={"type": "fruit"}),
        ])
        try:
            hits = await store.asimilarity_search_with_score("Green tea", k=1, filter={"type": "drink"})
            print(hits[0][0].id, hits[0][1])
            await store.aadd_texts(["Black tea"], [{"type": "drink"}], ids=["tea"])
            retriever = store.as_retriever(search_kwargs={"k": 1})
            print(await retriever.ainvoke("Black tea"))
        finally:
            await store.adelete(ids)


asyncio.run(main())
```

## Data and lifetime

- `connect(..., options=...)` accepts the client's `Options` for addressing,
  TLS and timeouts. The context closes its own session on exit. Stored data
  remains in the cluster. Use one asyncio loop for the lifetime of the session.
- With a caller-owned map, use `CoherenceVectorStore(cache, model, dimensions=8)`
  or `await CoherenceVectorStore.afrom_documents(docs, model, cache=cache, dimensions=8)`.
  The caller manages that session and map. The adapter never clears or
  destroys a map, releases a borrowed handle, or changes indexes.
- Use one model and dimension per map. The keys are nonempty strings. Explicit
  IDs override document IDs, and missing IDs receive UUIDs. Duplicate batch
  IDs are rejected. Writing an existing ID replaces the full document.
  `aget_by_ids` omits misses and repeats. `adelete` requires explicit IDs.
  An empty list changes nothing.
- Each value is a Coherence `DocumentChunk` with a normalized `FloatVector`
  separate from metadata. Metadata names are ASCII identifiers. Values may
  be strings, booleans, signed 64-bit integers or finite floats. Omit absent
  fields. Nulls, nested values, dotted paths and filter operators are unsupported.
- A nonempty `filter` mapping combines equality tests with AND **before**
  selecting the nearest `k`. Use the same scalar types as the stored values.
  Omit the filter for unrestricted search. `asimilarity_search_by_vector`
  accepts a precomputed vector. The store uses brute force, with no index
  prerequisite or ordering guarantee among ties.
- Raw scores are cosine distances, with smaller values closer. LangChain
  relevance scores use `1 - distance / 2`, clamped to [0, 1]. Use
  `await retriever.ainvoke(...)` for similarity or relevance-threshold
  retrieval. Synchronous calls and maximal marginal relevance are unsupported.
- Errors and cancellation propagate. A failed bulk write or a series of
  removals may have changed some entries. Check affected IDs before deciding
  how to recover. The adapter does not automatically replay mutations.

## Test and maintain

From this directory, run the following in a fresh environment. Live tests
require a disposable service and destroy only their uniquely named test maps.

```sh
python -m pip install '.[test]'
python -I -m pytest -q tests/test_store.py
LANGCHAIN_COHERENCE_ADDRESS=127.0.0.1:1408 python -I -m pytest -q tests/test_live.py
```

The live suite includes LangChain's standard async vector store tests.
The standard suite skips its synchronous cases. CI builds the wheel from
the source distribution and tests the installed package. The minimum Core
run uses the Linux CI constraints in `requirements.txt`. The second run
resolves the newest compatible dependencies. Reproduce both from the
repository root with `tests/scripts/qualify-langchain.sh` and a running
test service. Set `LANGCHAIN_COHERENCE_ADDRESS` if it is outside
`127.0.0.1:1408`.

The Coherence Python client maintainers own this integration, its compatibility
matrix and its independent version in `pyproject.toml`. Report issues in
[oracle/coherence-py-client](https://github.com/oracle/coherence-py-client/issues).
Review dependency updates against a released client and run the installed
wheel tests before each release. The client release workflow does not publish
this package. Publication requires separate approval.

[Issue #564](https://github.com/oracle/coherence-py-client/issues/564) follows
the original [LangChain proposal](https://github.com/langchain-ai/langchain/pull/32289).
This independent implementation avoids a global document serializer and keeps
the caller's documents unchanged.
