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
182 and 303 ms. Each corresponding v0 p99 was under 6 ms. This also appeared
in a pilot run. The cause remains open in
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
