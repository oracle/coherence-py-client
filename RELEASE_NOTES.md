# Coherence Python client release notes

## Unreleased

**Empty key selections can affect the whole cache in the published 2.0.4 client.**
On gRPC v0 an empty list of keys and an omitted selection have the same wire
representation. An entry processor can therefore change every entry. Aggregations
can include rows outside the intended selection.

Until you have verified an updated client, materialize the selection once and
skip the call to `invoke_all` when the requested key set is empty. For an
aggregation over zero entries, pass `filter=Filters.never()` and omit `keys`.
This preserves the aggregator's own empty result. Keep an omitted selection
for operations that intentionally target the whole cache.

The candidate includes these corrections.

* [#474](https://github.com/oracle/coherence-py-client/pull/474) keeps explicit
  empty selections empty on both protocols. A keyed invocation does no work.
* [#477](https://github.com/oracle/coherence-py-client/pull/477) checks reducer
  identities, rejects keys that collide in a Python dictionary and retains
  nullable results.
* [#478](https://github.com/oracle/coherence-py-client/pull/478) validates JSON
  bulk targets and replies. Duplicate write targets and lossy keys fail before
  dispatch. Supply distinct keys to the client. Python itself can already have
  collapsed keys such as `True` and `1` in a set or dictionary.

An unreleased wheel can still carry the development version `2.0.4`. Use its
SHA-256 digest to distinguish it from the wheel on PyPI. Follow
[#481](https://github.com/oracle/coherence-py-client/issues/481) for published
artifact verification.
