<!--
Copyright (c) 2027 Oracle and/or its affiliates.
Licensed under the Universal Permissive License v 1.0 as shown at
https://oss.oracle.com/licenses/upl.
-->

# Native asyncio Extend cache proof

[Python #574](https://github.com/oracle/coherence-py-client/issues/574)
checks whether an older Python application can update a newer Java value
through a native Extend connection. The proof lives in
[`_extend.py`](../../../src/coherence/_extend.py) and
[`_extend_wire.py`](../../../src/coherence/_extend_wire.py).
[Python #575](https://github.com/oracle/coherence-py-client/issues/575)
also exercises the [public session API](../../../docs/sessions.rst#selecting-the-session-transport)
through the same native connection code. gRPC remains the default.
The test uses a direct TCP connection to the Java proxy.

[Python #595](https://github.com/oracle/coherence-py-client/issues/595)
covers bundled reads, puts and confirmed removals on the negotiated cache protocol
versions. The readiness peers verify stored values after the client exits.
The CE 26.10 proof also checks associated keys, mapped nulls and typed
and encoded near readers. It holds a reply after a second session sees
both writes. Java checks the later write survived reconnection.

## Reproduce from the repository root

Use the project’s Poetry environment and JDK 21 on PATH. The live test
verifies the SHA-256 of the Maven Central
`com.oracle.coherence.ce:coherence:26.10` core JAR before compiling or
running the peer. It uses a temporary class directory and local ports.
For the same-member gRPC comparison used in CI, include the Maven
classpath steps below. Omit them to run with the core JAR alone.

```sh
poetry install
poetry run python -m pytest -q tests/unit/test_extend*.py
export EXTEND_COHERENCE_JAR="$HOME/.m2/repository/com/oracle/coherence/ce/coherence/26.10/coherence-26.10.jar"
export EXTEND_GRPC_CLASSPATH="$(mktemp -d)/classpath"
mvn -B -ntp -f tests/coherence-server/pom.xml -Pgrpc -Dcoherence.version=26.10 \
  org.apache.maven.plugins:maven-dependency-plugin:3.8.1:build-classpath \
  -Dmdep.outputFile="$EXTEND_GRPC_CLASSPATH"
poetry run python -m pytest -q -s tests/extend_proof.py tests/extend_connectivity.py tests/extend_continuous.py
```

The first test suite uses recorded and scripted replies and requires no
Java member. The [live test](../../extend_proof.py) runs in the CE 26.10
CI jobs with the original 26.10 core pinned independently of later patches.

## Verify cache readiness

The CI job also runs `test_java_readiness` on four SHA-256 pinned core JARs.
For local coverage set `EXTEND_COHERENCE_V10_JAR` to the CE 14.1.1-0-29 JAR
`EXTEND_COHERENCE_V11_JAR` to the CE 14.1.2-0-10 JAR, and
`EXTEND_COHERENCE_V12_JAR` to the CE 15.1.1-0-6 JAR in addition to
`EXTEND_COHERENCE_JAR` above. The older cases skip when their paths
are omitted. Each case runs a fresh isolated proxy.

[ReadyPeer.java](ReadyPeer.java) and [readiness.xml](readiness.xml) match
the [Go readiness proof](https://github.com/oracle/coherence-go-client/tree/7830a11dd3e4a8c929f2e689a75489933f404f13/coherence/internal/extend/testdata).
Java seeds a stored key and checks that a second service has no storage owners.
The oldest proxy selects NamedCache 10. Python rejects readiness there
without sending request 61. The other proxies select 11, 12 and 13 respectively and return true
and false for the two services. Java verifies the Python write in every case.

## Verify maintained aggregation

[Python #599](https://github.com/oracle/coherence-py-client/issues/599)
adds [continuous tests](../../extend_continuous.py) to the installed suite.
The four readiness profiles reject request 62 below NamedCache 13 and
verify Count/LongSum and empty selections on 13. The same stock CE 26.10
[Java remote peer](ContinuousPeer.java) registers a shared Count;
Python gRPC registers a LongSum queried through native Extend and Java.
Java verifies storage, release does not remove definitions, and explicit
removal affects equivalent peers.

[The owner peer](ContinuousOwnerPeer.java) adapts the
[Go qualification](https://github.com/oracle/coherence-go-client/tree/53d1ba72a1c106419f9ef1fe42372e3736d25736/coherence/internal/extend/testdata/continuous).
A storage-disabled current proxy must reject registration with a sole
15.1.1 owner and accept it with a sole 26.10 owner. This does not qualify a
rolling mixed-owner cohort. Independent sessions confirm applied register
and remove operations while an opaque relay holds their replies. Canceling
those calls preserves uncertainty without replay or automatic reinstall.
The test retains actual class origins and checks every owned JVM exit.

## Verify native tracing

The [Java peer](tracing/TracePeer.java) adapts the
[Go tracing observer](https://github.com/oracle/coherence-go-client/tree/a9f4bbf7dcf1a124f0fb907eac53ab0f5c6b759d/coherence/internal/extend/testdata/tracing).
Only the observer JVM uses the OpenTelemetry SDK. It exports spans to
memory without a collector. The test matches the remote parent and state
on each cache service, key and filter registration, read, write and
isolated bundle request. It follows the delivered event's span back through
storage to the initiating write and checks an unrelated untraced write.

Set `EXTEND_COHERENCE_V12_JAR` to the CE 15.1.1-0-6 core JAR and
`EXTEND_COHERENCE_JAR` to the CE 26.10 core JAR. Set `EXTEND_OTEL_DIR`
to a directory with the ten [pinned JARs](tracing/jars.sha256) from
Maven Central, group `io.opentelemetry`, version 1.69.1.
Run `python -m pytest -s tests/extend_proof.py::test_java_tracing`.
Each case checks the file digests before compilation and runs on its
own proxy. The two older readiness deployments keep their original
profiles without any Java telemetry libraries.

## Verify numbered queries

[Python #597](https://github.com/oracle/coherence-py-client/issues/597)
uses the same four deployments. Check forward, reverse and direct pages,
ties, missing keys, mapped nulls and a short final page. The proxy returns
a member cookie for unordered pages. For ordered pages it can send a
prefix of candidates in arbitrary order. Sort and slice on the client.
Only the pass-through POF profile with null value anchors is qualified.

On CE 26.10 the live suite also checks 128/128/1 batches across ordinary
transfer boundaries, withdrawal after a peer truncate, and explicit
restart after both kinds of mTLS proxy loss. The scripted tests keep
malformed page state and late replies off live services.

## Exercise an installed client

For [Python #581](https://github.com/oracle/coherence-py-client/issues/581),
use the same JDK, Maven classpath, OpenSSL and keytool as the live tests.
After the Maven step above, run the following from the repository root
with a supported Python interpreter on PATH.

```sh
work=$(mktemp -d)
poetry build --format wheel --output "$work/dist"
bash tests/scripts/install-consumer.sh "$work/dist/"*.whl "$work/consumer"
bash tests/scripts/qualify-extend.sh "$work/consumer"
```

The scripts create a fresh virtual environment outside the checkout, verify
package bytes against the wheel and source, and run the mixed consumer with
only runtime dependencies. The last script then installs pytest and runs
the existing live suites in that environment. Retain the wheel digest and
logs. The temporary directory belongs to the caller.

[The consumer](../../transport_consumer.py) follows the same shared-cache
profile as [Go #472](https://github.com/oracle/coherence-go-client/pull/472).
For each of two fresh stock CE 26.10 servers, one with the v1 service enabled
and one with it disabled, it opens default JSON and explicit POF gRPC sessions
alongside native POF Extend. [The peer](ConsumerPeer.java) checks one POF
storage member, both edits to the same parcel, numeric key widths, partition
affinity and final values. Each transport acts as writer and observer for
events, filtered queries, Long sums and peer destruction. A relay withholds
an Extend write reply until gRPC observes 77. After cancellation, gRPC
replaces it with 78. The retained Extend handle and Java must both see 78.

The [classpath manifest](ce26.10.sha256) pins the full graph resolved by
the command above. The JVM class log identifies the loaded cache, gRPC,
JSON, POF and model providers. For another server build, qualify an
independent set of dependencies and expectations. Keep the stock baseline
intact. The mixed test covers caches. Topics and queue tests below have their
own service and provisioning requirements.

## What the live test proves

The [Go proof](https://github.com/oracle/coherence-go-client/tree/88b1e9fbf9c0253f89db0c7ad96d08bdc6838313/coherence/internal/extend/testdata)
supplies the four portable classes and the original XML resources adapted here.
[Peer.java](Peer.java) adapts its Java storage observer to check Python
writes. Java instruments the classes with PortableTypeGenerator, starts
one storage member with a TCP proxy and seeds a parcel under a composite
key (10001, tenant `shipment`, long ID 9000000001).

Python opens two connections for each of the internal and public exchanges. Both connections use Messaging 3, CacheService 2
and NamedCache 13. Channel zero may reply with its pre-negotiation factory
version 4. After ensuring the cache, the client accepts its returned channel
on the same connection. Control messages use indexed POF properties. Each
application key and value is a Java Binary containing a complete POF frame.

* A singleton GetAll (21) checks the returned key bytes and distinguishes
  an empty map from a row holding POF null or integer zero in one operation.
* Python knows Asset 8101 v1 and Parcel 8103 v2. It checks a byte-exact
  round trip before changing the name and weight with `with_changes`.
  The generated Java object carries data version 5 at all three levels.
  Java checks the edits and the preserved department, intermediate Tracked
  8102 data and nested Destination 8104 with the city Zürich.
* Put (5) and Remove (6) request the previous value in properties 4 and 2
  respectively. Put omits expiry. The public exchange checks previous values,
  including a null, and uses the returned parcel to restore the first edit
  through the other session before Java verifies the final contents.
  Release sends a one-way channel close and retires aliases for that session.
  Reacquiring the cache leaves its contents intact. Releasing the old handle
  again cannot affect the new handle. The second connection remains usable
  after the first closes. Java reads back the final state and exits cleanly.

## Operations and continuation

[Python #577](https://github.com/oracle/coherence-py-client/issues/577) adds
the association and partition fixtures from [Go #466](https://github.com/oracle/coherence-go-client/pull/466).
Both providers run the same POF reads, frame forwarding, conditional writes,
empty selections, composite results, wide Long aggregation, indexes and
bounded ordering against separate caches on the same member. Java checks
the final rows, null membership and exact numeric types independently.

The native test uses an associated key (10004) with the same tenant and
different long IDs. It checks single, conditional and batch expiry. One
4 KiB value in each of 257 partitions forces multiple responses for Query
and InvokeFilter. The keys-only query returns the same 257 keys in under
16 KiB of reply bodies. A separate cache with one 4 KiB key in each
partition forces multiple keys-only responses. The listener test checks
keys-only view membership after an independent write and removal.
A second filtered invocation stops after the first
fragment. Java verifies that a strict subset of the updates persisted.
Scripted tests exercise malformed responses, unrequested keys, reused
channels, cancellation and traversal limits without sending malformed
requests to a running cluster.

## Bounds and failures

Each connection admits one operation at a time. Frames are bounded to
16 MiB. Admission and the exchanges for an operation share a ten-second
budget. A cancelled waiter sends nothing. After dispatch, a failed exchange
retires the connection. A lost or invalid confirmation raises
`UncertainWrite` for mutations. Cancellation after dispatch preserves
`asyncio.CancelledError` with `UncertainWrite` as its cause. Neither
cancellation nor local completion guarantees rollback. The proof never
replays a mutation.

## Routing and recovery

[Python #576](https://github.com/oracle/coherence-py-client/issues/576) adds a
[separate live test](../../extend_connectivity.py) using the
[Go routing fixtures](https://github.com/oracle/coherence-go-client/tree/9970a1b7f33818e3fca0c7e088aff347f7d777b7/coherence/internal/extend/testdata)
`Routing.java` and `routing.xml`. It needs keytool and OpenSSL with
`req -addext` on PATH. It generates temporary certificates for mutual TLS,
runs on local ports and checks the same stock JAR digest.

The first Java member owns storage and NameService. A second proxy attracts
redirects. The test checks direct and scoped connections, fixed TLS authority,
refusals and independent readback. An opaque relay drops a write confirmation.
After cancellation, the next read sees a newer update by another session.
The test stops the second member gracefully, then repeats with another member
and a planned SIGKILL. Each time, the retained handle recovers on a later call
using the first member. Java verifies storage and the test checks process exits.

## Subscriptions

[Python #578](https://github.com/oracle/coherence-py-client/issues/578)
uses two sessions to exercise overlapping key and filter subscriptions,
owner-specific priming, projections, typed and encoded near reads, continuous
views, truncate and destroy. The two-proxy test also keeps a subscribed handle
on the departing proxy. Its view must withdraw at disconnect, rebuild on
the remaining proxy and observe new writes along with the near reader.
A removed owner must stay removed. The ordinary session still checks recovery
on a later call. The scripted tests cover malformed and late notifications,
storage loss, consumer overflow and unacknowledged changes.

[Python #596](https://github.com/oracle/coherence-py-client/issues/596)
checks key, current-entry and proposed-value guards on NamedCache 10 through 13. On CE 26.10 an independent session races changes against view
membership, checks expiry and reads a registered POF record. With a
write reply held, that session replaces the applied 77 with 78. Canceling
the first call must preserve 78 and the read-only transition after
recovery. Java verifies the final values, excluded rows and mapped null.
Both proxy shutdown modes also require a guarded write through the
recovered view.

Use only isolated test caches. Follow the remaining profiles under
[epic #573](https://github.com/oracle/coherence-py-client/issues/573).

## Native Topics

[Python #579](https://github.com/oracle/coherence-py-client/issues/579)
runs in the same CE 26.10 proof. The three-channel configuration and
[Java observer](TopicPeer.java) follow the
[Go exchange](https://github.com/oracle/coherence-go-client/tree/8d99064ee2cb0cb0752304be92d5ea6937c3dfe0/coherence/internal/extend).
[Python](../../extend_topics.py) uses public handles and separate
Messaging 3, TopicService 1 and NamedTopic 1 connections.

* Java publishes a Long on channel 1. Python loses the TCP connection before committing,
  receives the same position again, commits it and checks the empty restart.
  A separate Java group consumes and commits Python's two ordered Longs.
* Python holds deliveries on every channel before another member joins
  the group. The test follows the actual reassignment, checks redelivery,
  and rejects stale commits both before and after the channels return.
* A test hook holds the real publish reply before decoding it. A second
  session confirms one retained message before cancellation. The test
  checks two stored positions after the subsequent publish, consumes
  both values in order, commits them and checks the empty group. Cache
  reads still use the original generation.
* Scripted tests cover refused Topics negotiation, malformed POF, a
  confirmed prefix, revoked ownership while TCP remains connected,
  cancellation, and destruction notices preceding the service reply.

The socket loss and cancelled publish are independent scenarios. During
development, two closely spaced disconnects on the same CE 26.10 member
timed out. The topic service waited in `PagedTopicCaches.disconnected`
for the monitor held by a subscriber waiting for a service poll in
`ensureConnected`. This proof makes no recovery guarantee for overlapping
disconnects. It keeps the usual request deadline and never retries a
failed operation.

## Cache-backed queues

[Python #580](https://github.com/oracle/coherence-py-client/issues/580)
uses [stock Java queue processors](QueuePeer.java) with the same layout as
[Go #461](https://github.com/oracle/coherence-go-client/tree/1d96eb8e78749c8df1118ddd1711e2c9d25c9544/coherence/internal/extend).
Run the existing proof above. [Python](../../extend_queues.py) checks an
explicit FIFO or deque declaration per cache. Java provisions the indexes.

* MaybePagedQueueProcessor (792) must return false before QueuePeek (846).
  The ordinary and populated paged controls must retain their contents.
* QueueKey (840) uses a signed Long ID and a boxed Integer association
  derived from the UTF-8 name. Java checks the partition and actual keys.
  Long.MAX_VALUE selects the head, Long.MIN_VALUE the tail. QueueOffer
  (845) v2 uses the sign of a random nonzero invocation ID for the end.
  QueueOfferResult (841) reports the assigned index or rejection.
  QueuePoll (844) and peek both return QueuePollResult (842).
* Both clients insert and consume wide Longs and registered records.
  A binary-unit backing map with a 4096-unit limit rejects an 8192-character
  offer from each client. Java verifies that only the accepted items remain.
* Java inspects backing keys for positive, default and never expiry before
  comparing the next indexed head. An expiry in progress can temporarily
  make a peek appear empty.
* Java truncates and reprovisions a destroyed queue. Python also drops a
  live socket and withholds real offer and poll replies until Java observes
  their effects. Cancellation leaves the outcome uncertain and the original
  cache connection usable. The successor must see exactly the remaining data.
