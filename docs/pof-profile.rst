..
   Copyright (c) 2026, Oracle and/or its affiliates.
   Licensed under the Universal Permissive License v 1.0 as shown at
   https://oss.oracle.com/licenses/upl.

POF conversion and client costs
===============================

An encoded frame lets a relay skip application object construction.
A matching POF store also lets the server forward the Account payload
without calling the application codecs. A change to the client format alone
cannot remove conversion on a Java-serialized store. See :doc:`pof-support`
for the API and deployment constraints.

What crosses the proxy
----------------------

Read each **proxy** cell as POF reads / POF writes / Java reads / Java writes.
For example, ``1/0/0/1`` means one POF read and one Java write.
Every **storage** cell was ``0/0/0/0``. JSON parsing has no Account hook
in this fixture.

.. csv-table::
   :header: Client, Storage, Insert, Overwrite, Get, Put two, Get two

   JSON, POF, 0/1/0/0, 1/1/0/0, 1/0/0/0, 0/2/0/0, 2/0/0/0
   JSON, Java, 0/0/0/1, 0/0/1/1, 0/0/1/0, 0/0/0/2, 0/0/2/0
   Typed POF, POF, 0/0/0/0, 0/0/0/0, 0/0/0/0, 0/0/0/0, 0/0/0/0
   Encoded POF, POF, 0/0/0/0, 0/0/0/0, 0/0/0/0, 0/0/0/0, 0/0/0/0
   Typed POF, Java, 1/0/0/1, 1/1/1/1, 0/1/1/0, 2/0/0/2, 0/2/2/0
   Encoded POF, Java, 1/0/0/1, 1/1/1/1, 0/1/1/0, 2/0/0/2, 0/2/2/0

These counts held on v0 and v1 for the six builds listed in
:doc:`pof-support` (360 measurements). Each combination had a fresh cache
on two isolated JVMs. The Java
`S2 fixture <https://github.com/oracle/coherence/issues/217>`_
reset both members before each call and sampled after the response,
including the previous value on overwrite and the complete stream for bulk
reads. An independent storage observer then compared the logical bytes to
the Java reference. The observer did not change the counts. The bulk read
also requested an absent key. No listener, view or near cache was active.

The zero counts apply only to these Account operations. Measure server
key handling, filters, processors and event conversion separately. For example,
older v0 proxies could read and write both sides of a full key event.
See the `build 66 listener validation <https://github.com/oracle/coherence/issues/227#issuecomment-8106274025>`_.

Single-client profile
---------------------

One loopback run used CPython 3.13.15, grpcio 1.86.1, macOS arm64, JDK
21.0.13.1 and CE 26.10 build 123790 with separate storage and proxy JVMs.
All clients targeted the same POF service. Each string key, ``a`` or ``b``,
occupied 4 bytes. The outbound value was Account(Ada, 42 or 43,
EUR), **72 bytes in JSON** with the ``account`` alias and **21 bytes in
POF** with type ID 10002 and version 2. Sizes include the format marker
and exclude the protobuf and network envelopes.

:download:`Download the five runs per cell and build digests (JSON Lines) <pof-26.10.jsonl>`.

.. csv-table::
   :file: pof-results.csv
   :header-rows: 1

The clearest difference was payload size. The POF value was 51 bytes smaller
than JSON. Reusing frames did not consistently beat typed POF on this small
record. For example, v1 single-get p50 was 779 µs typed and 851 µs encoded.
The v1 two-key ``put_all`` had a long tail across all modes, with p99 between
182 and 303 ms. Each corresponding v0 p99 was under 6 ms. See the
two-key write investigation in
`#354 <https://github.com/oracle/coherence-py-client/issues/354>`_.

* **Calls/s** is median serial throughput across five runs. Each call counts
  once even when it carries two entries. **CPU** is median Python process CPU
  in microseconds per call across those runs. JVM CPU is outside this metric.
* **p50, p95 and p99** give nearest-rank wall time in microseconds from
  1,000 calls. Timing spans the awaited API, including consumption of the
  full bulk stream. The single put overwrites a value and returns the prior
  Account. Both write paths alternate balances. The harness checks results
  outside the latency timer.
* **Peak B** is the median incremental Python allocation peak in bytes per
  call for 30 separate calls traced with ``tracemalloc``. **Blocks** is
  the net change in live traced allocations over those 30 calls, excluding
  allocations attributed to the harness and tracemalloc itself. Short-lived objects and native
  gRPC allocations are outside that count.
* **Prep** is the median cost in microseconds of one isolated outbound
  serialization or one validation of an existing POF frame. Typed operations
  serialize values as part of the API call. Encoded puts reuse validated
  frames. Received frames still undergo structural validation. If a producer
  first creates POF from an object, include that cost in the application
  budget too.

Each protocol and mode used a fresh Python process and cache. The worker
ran 100 mixed cycles followed by 100 warm-up calls per operation, then five
runs of 200 calls. Setup, session negotiation, JVM startup, counter probes
and allocation tracing are outside the timed runs. The order was v0 then
v1, with JSON, typed POF and encoded POF in each. The JVMs were shared
across modes. This is a small-payload example under local scheduling and
JIT variation. Repeat it with representative values, traffic and concurrency
before deciding whether to pre-encode.

Two-key write latency
---------------------

In the local CE 26.10 run, the long waits occurred **inside the proxy's
synchronous cache call** when writing keys on different partitions. The same test on
27.01-SNAPSHOT build 68 did not reproduce the large p99. This comparison
does not establish a fixed version or a reason to change client protocols.

The table gives p99 in milliseconds over 1,000 sequential calls per cell.
Each cell used a fresh Python process, session and cache. Both JVMs stayed
up across cells within a build. The client used the same local setup,
Account values and warm-up as the single-client profile. The first
protocol was v0 on 26.10 and v1 on build 68. Both runs used Netty
and the default bulk TTL.

.. csv-table::
   :header: Mode, Keys, Python tracing, 26.10 v0, 26.10 v1, Build 68 v0, Build 68 v1

   Typed POF, "a,b", off, 7.133, 336.517, 8.625, 4.050
   Typed POF, "a,b", on, 9.425, 371.062, 11.542, 1.374
   Typed POF, "b,a", on, 4.424, 245.414, 3.816, 5.285
   Typed POF, a, on, 6.038, 5.631, 2.964, 1.598
   Typed POF, "a,z342", on, 3.347, 1.860, 4.095, 4.833
   Typed POF, "a,b,c,d", on, 16.825, 347.670, 3.601, 1.498
   Encoded POF, "a,b", on, 1.048, 218.162, 2.187, 0.889
   JSON, "a,b", on, 4.489, 213.989, 5.472, 2.603

In this 257-partition service Java mapped the POF keys ``a`` and ``z342``
to partition 187 and ``b`` to 0. The same-partition control changes the
second key's length too. Reversing insertion order kept the key/value
assignments. An independent Java reader verified the final bytes for
``a`` and ``b``. The storage codec counters remained zero. Only JSON
clients triggered proxy Account conversion.

For the traced 26.10 v1 typed ``a,b`` run, the p99s were 4.477 ms of client
process CPU, 370.719 ms from gRPC write return to reading the matching
``Complete``, and 0.697 ms from that read until the caller resumed. The
server's cache call alone had a p99 of 370.059 ms. These are independent
percentiles. Across the 76 calls taking at least 50 ms, the cache call
accounted for 98.95% of their combined wall time.

A separate v1 control with the
`Go client <https://github.com/oracle/coherence-go-client/tree/9f1b9a8211acac5e4ca7329a331543f24f2ae1fd>`_
gave 216.777 ms p99 for ``a,b`` and 1.432 ms for ``a,z342`` on 26.10.
For ``a,b``, the proxy's service poll inside ``BinaryMap.putAll`` took
215.988 ms p99. The interval from the last storage request handler's
return to the poll's return was 215.515 ms p99. This narrows the Java
investigation to response handling and wake-up. The timings alone cannot
distinguish transport, scheduling and notification delays.

For these local measurements, temporary JVM probes timed the v1
``putAll`` call inside ``NamedCacheProxyProtocol.onPutAll`` and the start of
``onCompleted``. The v0 probe covered Netty service entry through the async
completion callback. JVM probes remained enabled in both Python phases.
Calls were matched by protocol and ordinal with only one request in flight,
checking counts and that the server interval fell inside each client call
on the same host. Avoid subtracting monotonic timestamps across hosts.

An independent run with the Python client on a separate host reproduced
the long v1 waits for two typed POF keys on CE 26.10. Request IDs tied the
waits to the proxy's backing cache call. Stored bytes matched and the
Account codec counters stayed at zero.

Reproduce
---------

Use the Python project environment, Maven and JDK 21. Set ``FIXTURES`` to
``prj/test/functional/grpc-client-tck/fixtures`` in a checkout of
`oracle/coherence at a2163b9 <https://github.com/oracle/coherence/tree/a2163b9e3d960a980196788d77a8d71c0c643625/prj/test/functional/grpc-client-tck/fixtures>`_.
The runner checks the S1 1.1.0 manifest against the repository copy and
its SHA-256. From the Python repository root, use the following commands.

.. code-block:: bash

    export PYTHONPATH="$PWD/src:$PWD"
    work=$(mktemp -d)
    mvn -B -ntp -f tests/java/coherence-python-test -P-javax,-jakarta \
        -Dcoherence.version=26.10 dependency:build-classpath -Dmdep.outputFile="$work/classpath"
    python tests/scripts/pof-interop.py "$FIXTURES" "$work/classpath" > "$work/interop.log"
    python -m tests.pof_profile "$FIXTURES" "$work/classpath" > "$work/profile.jsonl"

The interop log includes one JSON object per conversion measurement with
``ce``, ``client``, ``protocol``, ``format``, ``service``, ``operation``,
``hooks`` and the stored bytes. The profile starts with build and digest
metadata followed by 24 rows. Each row records all five CPU and throughput
samples. Keep the two runs separate. CI runs correctness checks without
a machine-dependent latency threshold.

To repeat the client timing, use the same fixture checkout and classpath
as above. This example starts a disposable cluster, runs two fresh workers
and checks the stored values. Keep unrelated clients off the endpoint.

.. code-block:: bash

    PYTHONHASHSEED=0 PYTHONPATH="$FIXTURES/live:$PYTHONPATH" python - "$work" <<'PY'
    import json, subprocess, sys, tempfile
    from pathlib import Path
    import run as s2

    work = Path(sys.argv[1])
    deps = (work / "classpath").read_text().strip()
    with tempfile.TemporaryDirectory() as tmp, s2.cluster(s2.compile_fixture(deps, tmp)) as members:
        storage, proxy, port = members
        for protocol in ("0", "1"):
            path = work / f"trace-{protocol}.json"
            for member in (storage, proxy):
                member.request("reset", "OK")
            subprocess.run([sys.executable, "-m", "tests.put_all_trace", "127.0.0.1:" + port,
                            str(path), "--protocol", protocol, "--phase", "trace"],
                           check=True, timeout=190)
            name = json.loads(path.read_text())["cache"]
            for member in (storage, proxy):
                assert not any(member.counts().values())
            for key, balance in (("a", 42), ("b", 43)):
                assert storage.request(f"observe {name} {key}", "VALUE").lower() == s2.EXPECTED[balance]
    PY

For another pass, choose new output files. Use ``--phase clean`` to disable
client hooks or ``--keys a,z342`` to change the timed batch. The default
mode is ``typed``. For ``--mode json``, expect proxy POF reads and writes
instead of the zero-counter assertion. Mode ``encoded`` reuses S1 frames.

Each file contains raw nanosecond timestamps, CPU and wall percentiles in
microseconds, and clock anchors. The first timed write is number 202 after
one seed and two warm-up phases. In trace mode, ``lag_ns`` pairs each timer
sample with its delay relative to a 5 ms target. For v1 the trace records
the outer request ID, client write, optional response message, matching
``Complete`` read, observer completion, waiter signal and caller resumption.
A write can resume after the read. Write return measures local progress.
Server arrival requires independent instrumentation. The driver
does not install JVM probes.
