..
   Copyright (c) 2022, 2026, Oracle and/or its affiliates.
   Licensed under the Universal Permissive License v 1.0 as shown at
   https://oss.oracle.com/licenses/upl.

Serialization
=============

The Python client uses JSON by default. To use Portable Object Format (POF),
select it when creating the session. The session uses the same format and
scope when opening caches and reconnecting. Both formats use the external
serializer marker ``0x15``, so the marker alone cannot identify the format.

See :doc:`pof-support` for the operation matrix and JSON migration example,
and :doc:`pof-profile` for measured application codec calls and client costs.

Rolling out a schema change
---------------------------

Keep field indexes and widths stable. For example, the interoperability
fixture uses Account type 10002 with owner at index 0 and a 64-bit balance
at index 1. Version 2 adds currency at index 2. A version 1 editor reads
the existing evolvable object and calls ``account.with_changes(balance=43)``.
The retained data version stays at 2. A separate Java version 2 reader
checks the new balance and the original EUR currency. Reconstructing a
version 1 object from just the fields it knows loses the extra data.

Deploy compatible readers before enabling new writers. Test old and new
readers against the actual cache service, including nulls and missing
entries. To return to JSON, open a new default session in the same scope.
Verify server aliases and lossless conversion for every stored type before
switching writers back. If the older representation would discard fields,
keep POF writers or migrate the data explicitly.

These checks cover Python with Java fixtures on gRPC v0 and v1.
CE 14.1.1 has no gRPC test lane. Joint client compatibility is tracked
separately in `Coherence issue 219 <https://github.com/oracle/coherence/issues/219>`_.

JSON values across schema versions
----------------------------------

Use ``JsonEvolvable`` when an older Python model must edit a newer JSON
value without discarding fields it does not understand. This is opt-in;
ordinary JSON readers retain their existing behavior. Register aliases and
field mappings before creating a session.

.. code-block:: python

    from coherence.serialization import JsonEvolvable, mappings, proxy

    @proxy("account")
    @mappings({"display_name": "owner"})
    class Account(JsonEvolvable):
        json_fields = ("display_name", "balance")

        def __init__(self, name: str, balance: int):
            self.display_name = name
            self.balance = balance

    # cache belongs to a JSON session. Java's account alias must already
    # describe a compatible application type on the deployed server.
    account = await cache.get("Ada")
    await cache.put("Ada", account.with_changes(balance=43))

If the newer record also contains ``currency``, that property remains in
the edited value. Its subtree is retained as data without invoking Python
constructors, handlers or numeric conversion. Unknown numeric tokens,
string escape spellings, nested objects, arrays, explicit nulls and
metadata such as ``@version`` survive. In particular, a single escaped
Character must not be rewritten as a Java String. Whitespace and object
member order are not a byte-preservation contract. JSON evolution cannot
recover information already lost in a server-side conversion to JSON.

Declare Python attribute names in the immutable ``json_fields`` tuple.
``mappings`` assigns their wire names. Each session snapshots those names
and aliases. Decoding bypasses the constructor, and missing declared
properties stay absent. ``with_changes(optional=None)`` writes null;
``without_fields("optional")`` removes that declared property. Neither
operation changes an unknown property. Copying with these methods is
shallow for known values; unknown data is privately owned immutable text.
Use the nested model's ``with_changes`` when editing a child. Replacing
an entire child intentionally replaces that subtree, including its future
fields. Reconstructing a fresh object does not transfer future data.
``flatten_to_dict`` is an ordinary decoded projection; it does not carry
the retained state or exact fractional tokens into a reconstructed object.

Decoded values can only be written using a compatible alias and field
mapping. Renaming a Python attribute while keeping the same wire name is
an application migration: reread with the new registration, rather than
writing an old instance under a different schema. Wire-field renames and
unknown-field removal require an explicit application migration. No
version comparison or automatic version increment is performed.

Supported readers and boundaries
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

* Ordinary dictionaries retain properties, but ordinary floating-point
  decoding can round fractional JSON tokens. This is not exact future-data
  retention.
* Existing ``proxy`` classes accept extra attributes when their object
  layout permits it. Their serializer omits underscore-prefixed attributes
  and represents embedded dictionaries as Java maps. They are not an
  evolution guarantee.
* ``JsonEvolvable`` supports explicitly declared stored attributes,
  including slots and required dataclass fields. Class defaults,
  descriptors, custom state/reduction hooks and jsonpickle handlers on an
  evolvable model are rejected. Constructors are not a schema reader.
* Application codecs may handle known field values through the existing
  JSON stack. Unknown values never pass through those codecs. A custom
  schema reader that builds a fresh object from selected fields must not
  claim preservation; use an evolvable model or retain and edit the full
  original document explicitly. There is no Marshmallow integration.

Duplicate properties, nonfinite bare JSON numbers, invalid Unicode,
Python object metadata, incompatible bindings, undeclared attributes,
cyclic containers and ambiguous field mappings fail locally. Each
retained record and the combined edited record are limited to 16 MiB,
100,000 JSON values and 64 levels below the root. Known fields use their
normal codecs; use the existing Decimal/large-integer representations
when their exact numeric type matters.

These models are values only. They are rejected as cache keys, including
inside compound keys; key identity remains governed by the existing JSON
key rules. A cache put replaces the whole value and does not provide an
atomic property patch or protect against a concurrent writer. Use a
suitable conditional operation when concurrency requires it.

The interoperability tests have a newer Java application write and read
an aliased model through both gRPC protocols and both Java and POF
storage. They independently check nested future properties, null versus
missing members, metadata, exact integer/decimal values, Character/String
types and underscore-prefixed fields after single and bulk Python edits.
The default Java JSON serializer omits null-valued object properties before
sending them to the client. Those members are absent in the received JSON;
retention cannot reconstruct them. The live tests check that omission
explicitly, while array nulls and locally supplied explicit null members
are retained. Applications must separately qualify their Java alias, serialization
allowlist, POF registration and schema conversions. POF evolution does
not imply JSON evolution, or the reverse.

.. _native-pof:

Native POF (experimental)
-------------------------

Use a proxy configured for ``pof``. For application types, agree on type IDs,
versions, field indexes and field types with every reader before writing data.
Import the value types from ``coherence.pof``. The following example uses
a Java Long for a balance beyond the exact integer range of a double.

.. code-block:: python

    from coherence import Options, Session, pof

    async def example():
        session = await Session.create(Options(ser_format="pof"))
        try:
            cache = await session.get_cache("balances")
            balance = pof.Int64(9007199254740993)
            await cache.put("Ada", balance)
            assert await cache.get("Ada") == balance
        finally:
            await session.close()

Supported wire values
~~~~~~~~~~~~~~~~~~~~~

* ``None``, booleans, Unicode strings, Python ``bytes`` for Java byte arrays,
  ``pof.Binary(b"abc")`` for Java Binary and ``pof.Octet(255)`` for one
  unsigned byte. The same bytes in a Binary and a byte array have different
  wire types.
* Signed ``Int16``, ``Int32``, ``Int64`` and ``BigInteger``, plus IEEE 754 ``Float32`` and
  ``Float64``. Float32 rounds to binary32. Use these wrappers for numbers,
  including keys and nested values. Bare Python integers and floats are
  rejected because the Java width would be ambiguous.
* ``BigInteger`` accepts a Python integer in the signed 128-bit range.
  ``BigInteger(1)`` and ``Int64(1)`` identify different Java cache entries.
* ``BooleanArray``, ``CharArray``, ``Int16Array``, ``Int32Array``, ``Int64Array``,
  ``Float32Array`` and ``Float64Array`` hold tuples of native Python elements.
  ``CharArray`` uses integers from 0 through 65535 for individual UTF-16 code
  units, including unpaired surrogates. Float arrays accept Python floats
  and preserve signed zero. Use ``bytes`` for a Java byte array. Arrays
  cannot be used as cache keys.
* Lists and dictionaries with hashable keys. Use scalar keys for
  interoperability. Map iteration order affects the encoded bytes.
* Indexed ``UserType`` records with a type ID, a version and strictly increasing
  property indexes. Without a context, records remain data. The client never
  imports a class named in the payload. For example, the Java interoperability fixture uses
  ``pof.UserType(10002, 2, ((0, "Ada"), (1, pof.Int64(42)), (2, "EUR")))``.
* Compact constants for small integers, booleans, empty strings and
  collections, NaN and infinities retain their ``pof.Compact`` representation.
  A compact constant cannot identify the boxed numeric width of a cache key.

For example, these values keep the original Java types in a list or in
registered properties using ``write_object`` and ``read_object``.

.. code-block:: python

    from coherence.pof import BigInteger, CharArray, Int64Array

    values = [BigInteger(2**91), Int64Array((1, 2**53 + 1)), CharArray((65, 0x20AC))]

The codec limits each raw root to 16 MiB, 100,000 values and 64 levels below
the root. A missing entry and a serialized null can both return ``None``.
Use ``contains_key`` to check for an entry when the distinction matters.

The live tests cover single and bulk puts and gets, including previous values.
Use ``register_portable`` for Java's nested ``@PortableType`` layout as
described below. Use the explicit graph API below for shared records
and cycles.

Characters, decimals and tagged arrays
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Use ``pof.Char("€")`` for one Java Character. It accepts one Unicode scalar
from the basic multilingual plane. A plain Python string, even of length
one, encodes as a Java String.

Use ``pof.BigDecimal(unscaled, scale)`` or pass a finite Python Decimal to
``pof.BigDecimal.from_decimal``. The default width is the smallest that fits.
An explicit third argument preserves a required width. Decimal32 permits
7 digits with scales from -95 through 96, decimal64 permits 16 digits
from -383 through 384 and decimal128 permits 34 digits from -6143 through
6144. The result retains trailing zeros. Java BigDecimal has one zero sign.

.. code-block:: python

    from decimal import Decimal
    from coherence import pof

    amount = pof.BigDecimal.from_decimal(Decimal("12.50"))
    assert (amount.unscaled, amount.scale, amount.bits) == (1250, 2, 32)
    assert amount.value.as_tuple() == Decimal("12.50").as_tuple()

    items = pof.ObjectArray((pof.Char("a"), amount, None))
    sparse = pof.SparseArray(9, ((1, None), (8, items)))

``ObjectArray`` holds a tuple of separately typed elements. A Python list
encodes a collection. ``SparseArray`` takes a logical length and a tuple
of strictly increasing, zero-based index/value pairs. Index 1 in the
example holds an explicit null. Index 0 is absent. All nine slots count
toward the value limit. These four types are cache values only.

Aggregate and processor results retain the existing Python list and
Decimal representations for object arrays and decimals. Registered
objects within those results still follow their declared field types.

Uniform containers
~~~~~~~~~~~~~~~~~~

Use a uniform POF encoding when a Java schema declares the type of every
element once in the container header. The type is retained even when the
container is empty.

.. code-block:: python

    from coherence import pof

    readings = pof.UniformCollection(pof.Int64, (pof.Int64(1), pof.Int64(2)))
    labels = pof.ObjectArray(("left", "right"), element_type=str)
    codes = pof.SparseArray(20, ((7, "X"),), element_type=str)
    prices = pof.UniformMap(str, (("a", pof.Int64(2)),), value_type=pof.Int64)
    properties = pof.UniformMap(str, (("id", pof.Int32(1)), ("name", None)))

* Collections, sparse arrays and map declarations accept ``str``, ``bool``,
  ``Char``, ``Octet``, ``Binary``, ``Int16``, ``Int32``, ``Int64``, ``BigInteger``,
  ``Float32`` and ``Float64``.
* Uniform object arrays accept ``str``, ``Binary`` and ``BigInteger``. Java
  writes uniform boxed primitive arrays with the corresponding primitive
  array encoding. For example, an ``Integer[]`` written with the uniform
  Integer type reads as ``Int32Array``.
* A declared type requires exact, non-null elements. Omit ``value_type``
  for a map with uniform keys and individually tagged values. For nulls
  in other positions, use a plain list, dictionary, or a tagged object
  or sparse array. Java can select these forms when it sees a null.
* Uniform containers are values only. Choose POF storage when the wire
  declaration must survive. Conversion through Java storage can return
  ordinary lists, dictionaries and tagged arrays with the same contents.

Uniform application records and decimals
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Use ``pof.UniformRecord(type_id)`` or ``pof.UniformDecimal(bits)`` in a
collection, object array, sparse array or either slot of a uniform map.

.. code-block:: python

    from coherence import pof

    item = pof.UniformRecord(10012)
    width = pof.UniformDecimal(128)
    amount = pof.BigDecimal(125, 2, bits=128)
    prices = pof.ObjectArray((amount,), element_type=width)
    pending = pof.UniformMap(item, (), value_type=width)

For typed reads and writes, register the exact application class for
the declared ID (1000 or higher) in the session's ``PofContext``, even
for an empty container such as ``pending``. Each element retains its own
version and indexed properties. Record map keys can be unhashable.
The codec rejects duplicate encoded record keys.

A uniform decimal carries its width once in the header. Choose 32, 64 or
128 bits and supply ``BigDecimal`` values of that width. For example, Java
can use decimal128 for the entire array even when every coefficient fits
in decimal32. Mismatched widths raise ``PofError``. Each amount keeps its
own coefficient and scale, including trailing zeros.

POF dates, times and intervals
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Use ``pof.Date(year, month, day)``, ``pof.Time(hour, minute, second, nanos, zone)``
and ``pof.Timestamp(date, time)`` for Java calendar values. Months start at
one. Nanoseconds default to zero. Omitting the zone preserves a wall time
with no zone. Use ``"UTC"`` for UTC or ``pof.ZoneOffset(hours, minutes)`` for
an explicit offset. POF uses signed hours and unsigned minutes. Explicit
zero offset and UTC have different wire encodings.

.. code-block:: python

    from coherence import pof

    when = pof.Timestamp(
        pof.Date(2000, 2, 29),
        pof.Time(12, 34, 56, 123456789, pof.ZoneOffset(-3, 30)),
    )

For durations, use ``pof.YearMonthInterval(years, months)``,
``pof.TimeInterval(hours, minutes, seconds, nanos)`` or
``pof.DayTimeInterval(days, hours, minutes, seconds, nanos)``.
The client does not infer a POF type from Python's ``datetime`` classes.
Use these explicit types as values on POF storage. They are excluded
from cache keys.

.. warning::

   A successful write to Java storage does not guarantee a readable
   date, time or timestamp. The tested CE 26.1, 26.10 and 27.01 proxies
   rejected the corresponding ``java.sql`` classes on read. Older servers
   may apply their JVM time zone during conversion. Use POF storage for
   exact round trips.

POF near caching
~~~~~~~~~~~~~~~~

POF supports invalidating and refreshing near caches on v0 and v1. Set
``NearCacheOptions(mode="invalidate", high_units=1000)`` and pass it
through ``CacheOptions``. For full-event refresh use ``mode="refresh"``.
The legacy JSON ``update`` mode remains unsupported for POF.

Forwarding encoded values
~~~~~~~~~~~~~~~~~~~~~~~~~

Use ``cache.encoded()`` on a POF map or cache to forward existing frames
without a value class registration. Keys use the session's typed serializer.
The following example uses the Java Account v2 fixture (type 10002).

.. code-block:: python

    from coherence import PofFrame

    async def forward(source, destination):
        raw = source.encoded()
        frame = await raw.get("a")
        if frame is None:
            return None
        assert isinstance(frame, PofFrame)
        return await destination.encoded().put("a", frame)

    account = PofFrame(bytes.fromhex("15929c0102004e0341646101422a024e0345555240"))

``PofFrame`` takes ownership of immutable bytes, copying mutable input.
Use ``bytes(frame)`` or ``frame.data`` to read them. Validation requires one
external marker and one complete root in the supported subset, with the
same limits as the typed reader. A root with type ID 21 can legitimately
start with another ``15``. Validation checks structure, leaving schema
compatibility to the application. Ordinary Python ``bytes`` remain a
logical byte array. Frames cannot be used as cache keys or JSON values.

An unread trailing property in an evolvable record is validated using
the same limits and preserved byte-for-byte. Its nested application types
do not need to be registered. This includes uniform application records.
An older reader can edit a known field while leaving a uniform container
or Java ``RawQuad`` untouched. The unread fields and known fields share
the same byte, item and nesting limits.

A tagged ``RawQuad`` is an opaque 16-byte payload. ``PofFrame`` can carry
it at the root or in an indexed property. Direct typed decoding raises
``UnsupportedType``. Python does not convert the payload to a float or
infer classes by Java reflection. Use POF storage for byte-exact
forwarding. Conversion to Java objects requires compatible server mappings.

Reference-enabled record graphs
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Use ``pof.GraphRecord`` with a Java POF context configured for references
and matching application type IDs. Build the graph locally, then send or
receive the complete frame through ``cache.encoded()``. No Python class
registration is needed.

.. code-block:: python

    from coherence import pof

    root = pof.GraphRecord(10020, fields={0: "root"})
    child = pof.GraphRecord(10020, fields={0: "child", 1: None, 2: root})
    root.fields.update({1: child, 2: child})
    frame = pof.encode_graph(root)

    copy = pof.decode_graph(frame)
    assert copy.fields[1] is copy.fields[2]
    assert copy.fields[1].fields[2] is copy

Supply a type ID of at least 1000, an optional version (default zero) and
fields in increasing index order. Only records have identity. Two records
with equal fields remain distinct. Each frame starts numbering at one.
References can point to the current record or a previously declared record.
Each declaration and each reference counts toward the usual POF limits.
Containers can hold records but do not carry their own identities.

``PofFrame`` validates the entire graph before forwarding. Each
``decode_graph`` call builds fresh records. Typed operations, cache keys,
unread evolution fields and local property edits do not accept references.
To change a graph, decode the whole frame, update the fields and encode it
again. This does not change server configuration.

Local record and sequence edits
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Use ``property(path)`` on a validated frame to inspect one slot without
an application registry. Pass a single index or a sequence of up to 64.
Each step selects a field of an application record (type ID 1000 or
higher) or a zero-based element of a collection, array or sparse array.
Every parent must exist. A missing field or sparse hole returns ``None``.
An explicit null returns a frame with bytes ``15 64``.

.. code-block:: python

    from coherence import PofFrame

    account = PofFrame(bytes.fromhex("15929c0102004e0341646101422a024e0345555240"))
    assert account.property(1) == PofFrame(bytes.fromhex("15422a"))
    updated = account.with_property(1, PofFrame(bytes.fromhex("15422b")))  # Long 43
    assert updated.property(2) == account.property(2)  # currency
    cleared = updated.with_property(0, PofFrame(bytes.fromhex("1564")))
    omitted = cleared.with_property(0, None)
    assert omitted.property(0) is None

Use ``with_property(path, replacement)`` to change a leaf. For example,
``[3, 0]`` selects the first element of a collection at record field 3.

* Supply a complete framed value. Tagged slots retain the exact encoding
  you choose, including compact constants and explicit nulls.
* Dense positions allow replacement only. A sparse position must be
  inside the declared length, including for insertion. Pass ``None`` to
  remove a field or leave a sparse hole. Removing an absent field or
  hole has no effect.
* A uniform element regains its declared type on read. Supply that same
  type when replacing it, including the numeric width or application
  type ID. Compact constants and nulls cannot replace uniform elements.
* A Java byte array exposes ``Octet`` slots. ``Binary`` and maps have
  no positional indexes. A lone UTF-16 surrogate can be preserved in a
  character array but cannot be read as a standalone ``Char``.

.. code-block:: python

    amounts = PofFrame(bytes.fromhex("15584202402a"))  # long[] {-1, 42}
    assert amounts.property(1) == PofFrame(bytes.fromhex("15422a"))
    updated = amounts.with_property(1, PofFrame(bytes.fromhex("15422b")))
    assert updated.data.hex() == "15584202402b"

The result preserves other bytes, including versions, unread fields and
array lengths. The complete edited frame must fit the byte, item and
nesting limits. Graph references are unsupported in these edits.

These operations are local and leave the original frame unchanged. Writing
the result with ``encoded().put`` replaces the whole value and can overwrite
concurrent changes. Use a server-side ``PofUpdater`` for atomic field updates
on POF storage.

Local map edits and binary changes
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Use a complete ``PofFrame`` as the map key. The editor matches the
exact bytes, including the type, numeric width, decimal scale and record
version. It never calls application readers or compares Python objects.
Even a record containing a list can identify a slot. Keep the same
key schema and writer on every participant. Different encodings can
still compare equal when Java materializes a map.

.. code-block:: python

    from coherence import PofFrame

    empty = PofFrame(bytes.fromhex("155b00"))
    key = PofFrame(bytes.fromhex("154e0161"))  # "a"
    null = PofFrame(bytes.fromhex("1564"))
    assert empty.map_value(key) is None

    added = empty.insert_map_value(key, null)
    assert added.map_value(key) == null
    updated = added.with_map_value(key, PofFrame(bytes.fromhex("15422a")))
    assert updated.without_map_key(key) == empty

    patch = added.extract_delta(updated)
    assert added.apply_delta(patch) == updated

``insert_map_value`` appends a new pair in wire order and rejects an
existing key. ``with_map_value`` requires an existing key and preserves
its position. ``without_map_key`` leaves an absent key alone. Duplicate
key encodings make a frame invalid. Uniform keys and values require
the exact declared types. Only tagged slots can contain a framed null.
To edit an embedded map, obtain it with ``property`` or ``map_value``
and write the edited frame back through its parent.

``extract_delta`` and ``apply_delta`` use Java's ``BinaryDeltaCompressor``
format over the complete frame, including the external marker. The
encoder can choose a full replacement or copy ranges from the base and
append literal bytes. Encoders can produce different patches that
reconstruct identical bytes. ``None`` means unchanged. An empty binary
is invalid, even when the target is a stored null.

**Retain the exact base.** The format carries no identifier for it.
Applying the patch to another base can produce a valid but incorrect
value. The decoder checks copy ranges, positive block sizes, canonical
packed integers and the final terminator. It limits each change to
100,000 blocks and 16 MiB plus two framing bytes. The complete result
must pass the usual size, depth and item limits. Neither map edits nor
binary changes support reference graphs. All operations are local.
A later ``encoded().put`` sends the whole value and can overwrite a
concurrent update.

Encoded cache operations
~~~~~~~~~~~~~~~~~~~~~~~~

Encoded reads and writes have the following behavior.

* ``get`` returns ``None`` on a miss. A stored null is a frame with bytes
  ``15 64``. A present value with an empty payload is invalid.
* ``put`` returns the previous frame, or ``None`` for an empty response
  field. A converting v1 proxy can return ``15 64`` for a first insert.
  The put result alone cannot prove previous membership.
* ``get_all`` streams typed keys and frames, omitting missing entries.
  ``put_all`` accepts a dictionary of typed keys to frames.
* Encoded reads bypass the near cache by default. To cache frames with
  typed keys, set ``encoded=True`` on the near cache when
  opening the handle. See :doc:`caches` for an example and byte accounting.
  Writes through either API invalidate affected entries. Encoded writes
  require a handle without typed full listeners or active views. The internal
  encoded refresh listener accepts unregistered value frames. For independent
  forwarding, use a separate session. The parent cache controls release,
  destruction and recovery.

.. warning::

   On gRPC v1, without :ref:`verified-v1-expiry`, ``put_all`` and
   ``put_if_absent`` reject nonzero TTLs (including -1) with
   ``ValueError`` before sending JSON, typed POF or encoded values.
   Affected proxies can acknowledge the write while storing nulls
   (`Java #234 <https://github.com/oracle/coherence/issues/234>`_).
   The default bulk TTL remains supported. Use individual ``put`` calls
   if you need expiry. These are separate operations. v0 accepts a
   single TTL for the batch.

Forwarding does not invoke a Python application value reader or writer.
Server-side conversion depends on the storage serializer. Matching POF
storage can preserve the frame even when an application type is unknown.
Java storage requires a compatible registered type. Verify both logical
bytes and application codec calls on the proxy and storage members before
claiming server-side pass-through.

POF queries and listeners
~~~~~~~~~~~~~~~~~~~~~~~~~

Use the existing builders for filters, extractors, processors and aggregators.
Choose explicit numeric widths for operands just as you do for stored values.
For example, with an Integer-valued cache opened in a POF session,

.. code-block:: python

    from coherence import Aggregators, Extractors, Filters, Processors, pof
    from coherence.event import MapListener
    from coherence.filter import MapEventFilter

    async def inspect(cache):
        identity = Extractors.identity()
        above = Filters.greater(identity, pof.Int32(10))
        subset = Filters.for_keys(above, ["a", "b"])
        rows = [(e.key, e.value) async for e in await cache.entries(subset)]
        count = await cache.aggregate(Aggregators.count(), filter=above)
        value = await cache.invoke("a", Processors.extract(identity))

        updates = MapEventFilter(0x29, above)
        listener = MapListener().on_any(lambda event: print(event.key, event.new))
        await cache.add_map_listener(listener, updates)
        try:
            await cache.put("a", pof.Int32(42))
        finally:
            await cache.remove_map_listener(listener, updates)
        return rows, count, value

* The supported extractors are identity, universal without arguments, and
  chained and multi-extractors. See :doc:`pof-support` for processors and aggregate results.
  Results retain their POF types, including Integer for count.
* Filters support always, never, present, comparisons, null tests, membership,
  collection and array containment, like, regex, between, all, any, and, or, xor and negation. Use ``Filters.for_keys`` only
  as the outer filter for entries, keys or values. Unsupported controls raise
  a local error before the request is sent.
* A bare listener predicate uses the all-events mask (0x07). For a filtered
  view, subscribe to 0x14 (deleted or left) as lite before 0x29 (inserted,
  entered or stayed within) as full. A shared lite listener can receive values.
* Query and index requests support safe, inverse and extractor comparators.
  Ordering is server-dependent. On the tested releases, v0 can compare
  encoded bytes and reject property comparators. The v1 proxy can return
  unordered rows when both the client and storage use POF. The client
  preserves the order returned by the server.

POF cache keys
~~~~~~~~~~~~~~

Use strings, booleans, boxed scalar values such as ``Int32`` and ``Int64``,
or a hashable portable key with stable indexed fields. Java Integer(1),
Long(1) and Boolean.TRUE represent three distinct entries. Python uses the
framed key bytes for POF event lookup. Keep a key's schema and contents
stable for its lifetime. Associated keys and explicit partition decorations
are outside this subset.

.. code-block:: python

    async def example_keys(cache):
        from coherence import pof

        values = {pof.Int32(1): "Integer", pof.Int64(1): "Long", True: "Boolean"}
        await cache.put_all(values)
        rows = await cache.get_all(set(values))
        assert {entry.key: entry.value async for entry in rows} == values

The client rejects ambiguous numeric keys, null, arrays, collections,
compact constants and duplicate POF encodings within a bulk request before
sending it. Python can collapse equal keys when building a set or dictionary,
before the client sees them. Use explicit widths from the start.

A registered key must round-trip to an equal object with the same hash
and the same POF bytes. The client checks the binding before sending the
key and checks that every decoded key reproduces its original bytes.
A mismatch raises ``PofError``. Use deterministic readers and writers.
For example, if Java writes a property with ``writeObject`` and a boxed
``Long``, use ``read_object`` and ``write_object`` with ``Int64``. The primitive
``write_int64`` can omit zero or compact one, changing the binary key.
Ordinary value decoding does not require this byte-for-byte match.

A missing key contributes no row to ``get_all``. For POF, ``get_or_default``
returns the default only for a missing entry. A present serialized null
returns ``None``.

Use ``await cache.contains_entry(key, value)`` to test a mapping in one
server operation. It bypasses near caching and compares the serialized
key and value using the configured server format. For example,
``await cache.contains_entry("a", None)`` checks for a stored null.
A missing key returns ``False``. This API works with JSON and POF.

Registering portable classes
~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Use ``coherence.pof.PofContext`` to bind classic Java ``PortableObject`` types
to ordinary classes or dataclasses. A session takes a snapshot of the
registrations when it starts. Two sessions can use different mappings for
the same type ID. A context requires ``ser_format="pof"``.

This example edits version 1 of the shared Account schema. A Java version 2
writer adds a currency at index 2. The client can change the balance without
understanding the currency.

.. code-block:: python

    from dataclasses import dataclass
    from coherence import Options, Session
    from coherence.pof import Evolvable, PofContext, PofReader, PofWriter

    @dataclass(frozen=True, slots=True)
    class Account(Evolvable):
        owner: str | None
        balance: int

    def read_account(reader: PofReader) -> Account:
        return Account(reader.read_string(0), reader.read_int64(1))

    def write_account(writer: PofWriter, value: Account) -> None:
        writer.write_string(0, value.owner)
        writer.write_int64(1, value.balance)

    context = PofContext().register(
        10002, Account, version=1, read=read_account, write=write_account
    )

    async def edit_account():
        options = Options(ser_format="pof", pof_context=context)
        session = await Session.create(options)
        try:
            cache = await session.get_cache("accounts")
            account = await cache.get("a")
            if account is not None:
                await cache.put("a", account.with_changes(balance=43))
        finally:
            await session.close()

For offline use, ``coherence.serialization.PofSerializer(context)`` takes
the same snapshot. Assign each exact application class a unique type ID
from 1000 through 2147483647. Versions default to zero. The reader must
return a fresh instance of the registered class. A context rejects unregistered
types and raw ``UserType`` values, including nested records.

Read and write the same indexes and types in strictly increasing order,
from 0 through 2147483646. Declaration order has no effect. The paired
``read_`` and ``write_`` methods support the following property types.

* ``int32`` and ``int64`` use Python integers and default to zero.
* ``boolean`` defaults to ``False``. ``string`` defaults to ``None``.
* ``read_object(index, cls)`` and ``write_object(index, value, cls)`` handle
  boxed values and registered objects. Missing or null objects read as
  ``None``. Use the exact class, including the width wrapper for boxed numbers.

Schema evolution
~~~~~~~~~~~~~~~~

Add new properties after existing ones. A reader can inspect ``reader.version``.
An ``Evolvable`` instance stores its ``data_version`` and the original bytes
of unread trailing properties outside the application fields. Writing uses
the greater of the incoming and registered version. The client validates
unread trailing properties using the same wire types and limits as
``PofFrame``. An older reader can preserve a nested type in that suffix
without registering it or invoking its reader. Reading that property
explicitly still requires a compatible typed binding.

For example, an Account v2 reader can change a balance on a v3 record
that adds a timestamp after the currency field. Writing the edited
instance retains version 3 and the exact timestamp bytes, including
fractions and zone information. Known fields and retained properties
share the same byte, depth and value limits, including after an edit.

Edit the instance in place or call ``with_changes`` on a dataclass. Creating a
new instance, using ``dataclasses.replace`` directly or making a generic copy
can lose the retained data. Write back through the same registration. The
client raises ``PofError`` for skipped intermediate properties, incompatible
edits or future data on a class without ``Evolvable``.

Inherited Java portable types
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Use ``PofContext.register_portable`` when Java uses
``PortableTypeSerializer``. Each class has its own nested record, type ID
and version. A base class and its subclass can both use property zero.
Keep ``register`` for classic ``PortableObjectSerializer`` data. Changing the
registration changes the wire layout.

.. code-block:: python

    from dataclasses import dataclass
    from coherence import pof
    from coherence.serialization import PofSerializer

    @dataclass(frozen=True, slots=True)
    class Person(pof.Evolvable):
        name: str | None

    @dataclass(frozen=True, slots=True)
    class Employee(Person):
        balance: int

    context = pof.PofContext()
    context.register_portable(
        10110, Person, version=1, fields=[pof.PortableField(0, "name", str)]
    )
    context.register_portable(
        10101, Employee, version=2, fields=[pof.PortableField(0, "balance", pof.Int64)]
    )
    codec = PofSerializer(context)
    incoming = codec.deserialize(codec.serialize(Employee("Ada", 42)))
    assert incoming.data_version_for(10110) == 1
    assert incoming.data_version == 2
    edited = codec.serialize(incoming.with_changes(balance=43))

Register a single chain of dataclasses, base first, starting at
``pof.Evolvable``. Match the IDs and versions in your Java POF configuration
and the indexes assigned by the Java writer or generated serializer.
Portable IDs also serve as property indexes, so use 1000 through 2147483646.
List each level's new constructor fields once in increasing index order.
Registration checks duplicate IDs, classes, names, shadowed fields and
indexes. No class names are loaded from a payload.

Use ``str``, ``bool``, ``pof.Int32`` and ``pof.Int64`` for the Java string,
boolean, int and long methods. Both integer fields hold Python integers.
For ``writeObject``, set ``boxed=True`` and supply the exact value class,
such as ``pof.Int64`` for a boxed Long. Register nested application classes
before declaring their fields in another type.

When a new Java writer adds fields at the end of several levels, the old
reader preserves each suffix and any unknown intermediate levels independently.
``data_version`` describes the leaf. ``data_version_for(type_id)`` reports
the received version for that level or zero when absent. A newer reader
supplies the usual missing-field defaults for a newly introduced base and
writes each level at the greater of its local and received versions.
Use the same context and ``with_changes`` to keep this data across edits.

The executable schema example is in ``tests/pof_hierarchy.py``. To compare
with Java, compile ``tests/fixtures/pof/HierarchyFixtures.java`` with the
target Coherence JAR and compare its output with ``HierarchyFixtures.hex``.
The interop suite also has Java read the Python edits under both schemas.
Live exchange uses POF storage. A converting service needs matching Java
types and serializers.

For local inspection without bindings, ``PofSerializer()`` reads supported
records as ``UserType`` data. Re-encoding those fields does not provide the
registered evolution guarantees. Use ``PofFrame`` for exact forwarding.
For an identity-wrapped graph, use ``pof.decode_graph`` instead.

JSON interoperability
---------------------

Out of the box, it's possible
to store any Python object in Coherence, however, these objects will only be understood by other Python clients.
This is fine if you're only using Python to access the cluster, but if the cluster will be accessed by other language
clients, such as Javascript or Go, it's best to use Java classes, known to Coherence server, representing the data model. The
following describes how to achieve interoperability with Java.

To begin, let's describe a simple Java class describing a Task for a TODO list application:

.. code-block:: java

  package common.data;

  import java.io.Serializable;
  import java.time.Instant;
  import java.time.LocalDateTime;
  import java.time.ZoneId;
  import java.util.Objects;
  import java.util.UUID;

  public class Task
       implements Serializable
    {
    // ---- data members ----------------------------------------------------

    /**
     * The creation time.
     */
    private long createdAt;

    /**
     * The completion status.
     */
    private Boolean completed;

    /**
     * The task ID.
     */
    private String id;

    /**
     * The task description.
     */
    private String description;

    // ---- constructors ----------------------------------------------------

    /**
     * Deserialization constructor.
     */
    public Task()
        {
        }

    /**
     * Construct {@link Task} instance.
     *
     * @param description  task description
     */
    public Task(String description)
        {
        this.id          = UUID.randomUUID().toString().substring(0, 6);
        this.createdAt   = System.currentTimeMillis();
        this.description = description;
        this.completed   = false;
        }

    // ---- accessors -------------------------------------------------------

    /**
     * Get the creation time.
     *
     * @return the creation time
     */
    public long getCreatedAt()
        {
        return createdAt;
        }

    /**
     * Get the task ID.
     *
     * @return the task ID
     */
    public String getId()
        {
        return id;
        }

    /**
     * Get the task description.
     *
     * @return the task description
     */
    public String getDescription()
        {
        return description;
        }

    /**
     * Set the task description.
     *
     * @param description  the task description
     *
     * @return this task
     */
    public Task setDescription(String description)
        {
        this.description = description;
        return this;
        }

    /**
     * Get the completion status.
     *
     * @return true if it is completed, false otherwise.
     */
    public Boolean getCompleted()
        {
        return completed;
        }

    /**
     * Sets the completion status.
     *
     * @param completed  the completion status
     *
     * @return this task
     */
    public Task setCompleted(Boolean completed)
        {
        this.completed = completed;
        return this;
        }

    /**
     * Returns the created date as a {@link LocalDateTime}.
     *
     * @return the created date as a {@link LocalDateTime}.
     */
    public LocalDateTime getCreatedAtDate()
        {
        return LocalDateTime.ofInstant(Instant.ofEpochMilli(createdAt), ZoneId.systemDefault());
        }

    // ---- Object methods --------------------------------------------------

    @Override
    public boolean equals(Object o)
        {
        if (this == o)
            {
            return true;
            }
        if (o == null || getClass() != o.getClass())
            {
            return false;
            }
        Task task = (Task) o;
        return Objects.equals(createdAt, task.createdAt) &&
               Objects.equals(completed, task.completed) &&
               Objects.equals(id, task.id) &&
               Objects.equals(description, task.description);
        }

    @Override
    public int hashCode()
        {
        return Objects.hash(createdAt, completed, id, description);
        }

    @Override
    public String toString()
        {
        return "Task{"
               + "id=" + id
               + ", description=" + description
               + ", completed=" + completed
               + ", createdAt=" + getCreatedAtDate()
               + '}';
        }
    }

.. note::
  Even though the Task type will be serialized as JSON to the client, the Task value stored in Coherence will still use
  Java or POF serialization for the value, thus the type will need to be marked as Serializable for Java serialization
  or PortableObject for POF serialization.

In order for the Task type to be JSON serializable, it needs to have an alias in a Java properties file on the
classpath called `META-INF/type-aliases.properties`.  This file defines a mapping between an alias and it's associated
type.  If the type being JSON serialized isn't present, a `com.oracle.coherence.io.json.genson.JsonBindingException` will
be thrown by Coherence.  The format for an entry (there may be multiple entries) in this file is simple:
`<alias>=<full-qualified-classname>`.  For the Task class described above, the entry will be: `Task=common.data.Task`,

With the alias defined within the `META-INF/type-aliases.properties` and on Coherence's classpath, it will be possible
to JSON serialize the Task.  The following is an example of the serialized result:

.. code-block:: json

  {
  "@class":"Task",
  "completed":false,
  "createdAt":1669671978888,
  "description":"Milk, bread, and eggs",
  "id":"0ebd49"
  }

Notice the properties defined in the Task class were serialized using the field names.  This behavior can be
overriden by annotating the appropriate field with the `jakarta.json.bind.annotation.JsonbProperty` annotation
passing the desired name:

.. code-block:: java

  @JsonbProperty("return")  // serializes as return instead of returnValue
  private boolean returnValue;

If a particular field shouldn't be serialized, annotate it with the `jakarta.json.bind.annotation.JsonbTransient`
annotation:

.. code-block:: java

  @JsonbTransient // field won't be included in the serialized result
  private long someInternalValue;


What about the `@class` attribute?  This is metadata that is inserted by the `coherence-json` serializer and is read
by the Serializer in order to deserialize the JSON payload into a Java object (in this case, the Task type).  The value
is the alias previously defined in the `META-INF/type-aliases.properties`.


That covers the basics for the Java side of the equation - let's cover Python.
In order for the Python version of the Task to be saved by the Python client to be deserialized as a Java Task it
must be decorated with `@coherence.serialization.proxy("<type alias>")` decorator providing the type alias already defined
in the `/META-INF/type-aliases.properties` (described above).  Here's the Python equivalent of the

.. code-block:: python

  from typing import cast
  from uuid import uuid4
  from time import time

  from coherence import serialization


  @serialization.proxy('Task')
  @serialization.mappings({"created_at": "createdAt"})
  class Task:

    def __init__(self, description: str) -> None:
        super().__init__()
        self.id: str = str(uuid4())[0:6]
        self.description: str = description
        self.completed: bool = False
        self.created_at: int = int(time() * 1000)

    def __hash__(self) -> int:
        return hash((self.id, self.description, self.completed, self.created_at))

    def __eq__(self, o: object) -> bool:
        if isinstance(o, Task):
            t: Task = cast(Task, o)
            return self.id == t.id and self.description == t.description and \
                self.completed == t.completed and self.created_at == t.created_at
        return False

    def __str__(self) -> str:
        return "Task(id=\"{}\", description=\"{}\", completed={}, created_at={})".format(self.id,
                                                                                         self.description,
                                                                                         self.completed,
                                                                                         self.created_at)


Take note that the properties of this class have the same names as those used in the Java Task version.
Except, however, for `created_at`.  This attribute uses snake case (Python's standard) and Java's version, `createdAt`
uses camel case.  It is of course possible to just rename the Python version to `createdAt`, but it's also possible
to use the `@coherence.serialization.mappings` decorator to provide a mapping of the Python attribute and its serialized
form.  In this case, the attribute `created_at` will be serialized as `createdAt`.  Similarly, when deserializing,
`createdAt` will be converted to `created_at`.  This is a somewhat contrived use-case, but it fairly demonstrates the
functionality should it be needed.

Also note the `@coherence.serialization.proxy` usage - the value passed is the type alias name that was
previously defined in the `META-INF/type-aliases.properties`.

Import your decorated types and apply ``@proxy`` and ``@mappings`` before creating a
session or a standalone ``JSONSerializer``. Each serializer captures the registered
aliases and field names for both encoding and decoding. Later registrations
affect only new serializers. Reconnecting an existing session keeps its original
mappings, including those used for events.
