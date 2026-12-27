# Python S4 interoperability peer

This test-only driver implements the [S4 v1 process contract](https://github.com/oracle/coherence/issues/219#issuecomment-8110922453)
(`f893d54696944c7536bb0e99b48b4847b1804cf7ddf047d3a747e9a7666b2176`).
It supplies all three Python roles. The [joint runner and sign-off](https://github.com/oracle/coherence/issues/219)
remain a separate step.

## Start a peer

From a clean checkout, run `poetry install` and use its interpreter. The command
below also works outside the checkout. Set `repo` to its absolute path.
Use an isolated plaintext fixture on the default scope. Unset any conflicting
`COHERENCE_SERVER_ADDRESS` or TLS overrides. Allocate a unique S2 cache per
scenario and start one persistent process per role against that same cache.

```bash
repo=/path/to/coherence-py-client
python_bin=$(cd "$repo" && poetry env info --executable)
export PYTHONPATH="$repo/src:$repo"
"$python_bin" -m tests.conformance.peer HOST PORT CACHE FORMAT ROLE
```

* Use `pof-s4-<run-id>-scores` or `java-s4-<run-id>-scores` for CACHE. The
  prefix selects storage. Choose `json` or `pof` independently for FORMAT.
  Use a fresh cache ending in `-evolution` for Accounts.
* ROLE is `writer`, `reader` or `subscriber`. Each can execute any supported
  operation. Direct reads and server queries use an uncached session.
  `PY_S4_NEAR=invalidate` (default) enables a 1 MiB front on the subscription
  session. `nearGet` requires an active subscription. Set `PY_S4_NEAR=off` to
  disable it.
* Send one UTF-8 JSON object per line, starting with `hello`. Wait for the
  correlated reply before sending another line. Read stderr separately.
  v0 opens the legacy stub directly. v1 negotiates and fails on a downgrade.
  The peer reports the local Git revision and digest-checked fixture in
  `hello`. Run from an unmodified checkout for revision attribution.

A minimal POF conversation on a fresh cache follows.

```jsonl
{"id":"h","op":"hello","args":{"contractVersion":1,"protocol":"v1"}}
{"id":"p","op":"put","args":{"key":"k","value":{"root":"Integer","value":12}}}
{"id":"g","op":"get","args":{"key":"k"}}
{"id":"q","op":"query","args":{"predicate":{"kind":"greaterThan","threshold":{"root":"Integer","value":10}}}}
{"id":"x","op":"close","args":{}}
```

The input limit is 1 MiB per request. The monotonic command budget defaults
to 15 seconds, with `deadlineMs` in 1–120000. Startup and close are capped
at 15 seconds. Invalid arguments yield a correlated error. Malformed JSON
or an invalid ID terminates the peer. A timeout returns a terminal error
and stops the peer with a separate 15-second cleanup budget. The runner
should enforce an outer process deadline and never retry an ambiguous write.

## Interpret the evidence

* A sentinel-aware `get` distinguishes absence from a present null. A null
  previous value from `put` or `remove` is ambiguous. The default result uses
  `previous: {present: null, value: null}` and `presenceSource: "unavailable"`.
  Only request `preflightPresence: true` in a runner-controlled phase with
  serialized writes and no expiry. Then `preflight-serialized` describes a
  separate existence check. There is no atomic prior-presence bit.
* Use the [S1 1.1.0 manifest and S3 transitions](https://github.com/oracle/coherence/blob/a2163b9e3d960a980196788d77a8d71c0c643625/prj/test/functional/grpc-client-tck/fixtures/pof/manifest.json)
  with SHA-256 `dfff94c06b9dc453cb5e7ffbdc80435aeb95841a749d1aa83bb58c6ebdda3c19`.
  For scores above 10, subscribe to lite mask 20 before full mask 41.
  For Accounts, the extension uses one full mask 41 with `{"kind":"always"}`.
  Wait for listener acknowledgements. With `view:true`, wait for the initial
  image as well. A snapshot only reads that image. It has a 4,096-row and
  4 MiB resident limit. The view and near cache share the cache stream.
* `interrupt` retires that stream and pauses its manager. Write through
  another role, then call `resume`. The peer verifies the pause survived,
  waits for renewed acknowledgements and waits for any view to be ready.
  Check the image against Java after writes settle. Events during the gap
  have no replay guarantee. The adapter keeps up to four logical generations
  and 1,024 rows per generation, returning `CURSOR_EXPIRED` on overflow.
  `unsubscribe` discards retained evidence. Filter IDs and generations are
  logical. The peer advertises no raw wire evidence, ACK UIDs or optional
  barriers.
* POF Longs use decimal strings. `editAccountV1` reads type 10002 through
  the old binding and updates the retained object. Only the known fields
  and data version are returned. Verify the future currency and stored
  bytes independently with Java.

## Reproduce the independent checks

Use the same Java checkout as the manifest link above. From the Python
repository root with Maven and JDK 21, run the following for CE 26.10.

```bash
fixtures=/path/to/coherence/prj/test/functional/grpc-client-tck/fixtures
poetry run tests/scripts/run-pof-fixtures.sh 26.10 "$fixtures"
```

CI runs this once per gRPC-capable CE line on Python 3.13. The pinned
S2 fixture starts separate storage and proxy JVMs on isolated ports.
[TypedMember](../fixtures/pof/TypedMember.java) adds a second writer and
independent Java v2 reader. The matrix prints JSON records beginning with
`{"s4":` to the test log. Each build has 28 checks.

| Scenario | Count | Observations |
| --- | ---: | --- |
| Scores | 8 | v0/v1 × JSON/POF × POF/Java storage. Eight S3 transitions, same-key markers, 28 filtered records with a view and two event-only records. Three forced view recoveries and one event-only restore. |
| Evolution | 4 | POF over each protocol and store. Verify the v2 → v1 edit → v2 round trip against storage bytes, events, the view and Java. Verify 9007199254740993 separately. |
| Overlap | 16 | Each score pairing with and without near caching. Two equal views and a third overlapping predicate. Close one, force a gap, check both remaining views against fresh reads and account for five public events. Reject entry and byte overflow and check cleanup. |

`remoteGets` counts calls to the remote key-read method during 100 serial
requests for an unchanged score. Recovery samples time the `resume` request
through ready acknowledgement including subprocess communication, excluding
the deliberate outage. These are functional measurements on loopback. See
the [POF profile](../../docs/pof-profile.rst) for separate warmed
operation costs, payload sizes and application codec measurements.
