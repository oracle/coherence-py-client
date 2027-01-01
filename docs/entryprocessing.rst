..
   Copyright (c) 2022, 2026, Oracle and/or its affiliates.
   Licensed under the Universal Permissive License v 1.0 as shown at
   https://oss.oracle.com/licenses/upl.

Entry Processing
================

Entry processors are a defining feature of Coherence and provide the ability
to send the data modification code into the grid and execute it where
the data is, against one or more entries.  This can not only significantly
impact how much data needs to be moved over the wire, but it also takes care
of cluster-wide concurrency control — each entry processor has the exclusive
access to the entry it is processing for the duration of its execution.

See the utility class `Processors <api_reference.html#processors>`_ for the
entry processors supported out-of-the-box by this client.

Reusing a processor chain
-------------------------

Keep the result of every ``and_then()`` call. Extending a chain creates a
new ordered list of steps. Earlier chains and their conditional wrappers
keep their original steps. The child processors are shared, so configure
them before composing the chain.

Logical-filter, chained/multi-extractor and composite-aggregator constructors
also copy their input lists. Universal-extractor parameter lists and method
or script argument lists have independent outer storage. Replacing, appending,
or removing an item in the caller's list does not change an existing control.
These are shallow copies: child controls and nested argument values remain
shared. Configure those objects before sharing a control between operations.

JSON validation checks known numeric operands, updater/manipulator children,
and method-invocation options after application encoding, before dispatch.
Zero operands, nullable ordinary update values, whole-value operations and
opaque method arguments remain supported. Unknown application control aliases
keep their own contracts. Method invocation still requires server-side support
and permission; successful local encoding does not establish either.

Invocations retain their encoded key targets while waiting for readiness.
Changing a caller-owned key or selection during that wait cannot redirect
the mutation or its near-cache invalidation. An empty prepared selection
remains empty even if the caller later adds keys.

.. code-block:: python

    reads = Processors.extract("name").and_then(Processors.extract("age"))
    update = reads.and_then(Processors.update("age", 42))

    # Only the second invocation changes the entry.
    name, age = await cache.invoke(key, reads)
    name, old_age, updated = await cache.invoke(key, update)

Each step contributes one result in order. Appending a composite as a
step keeps its results nested. If older code calls ``chain.and_then(step)``
for its side effect, change it to ``chain = chain.and_then(step)``.

For each reported row the client checks that a composite returned one result
per step, including nested chains and priority wrappers. A skipped conditional
can return null. A bulk invocation may omit a key entirely. A malformed row
raises an error and earlier rows remain delivered. Some mutations may already
have committed, so retrying a failed invocation can repeat a write.


Required conditions
-------------------

Supply a filter to ``conditional_put``, ``conditional_put_all``,
``conditional_remove`` and ``when``. Use ``Filters.always()`` to match
every entry. A missing condition is an error even inside a composite
or priority processor. Explicit ``Filters.all([])`` matches every entry
and ``Filters.any([])`` matches none.

The JSON client checks required controls after serialization, before
sending the request or invalidating near-cache entries. It follows
built-in control fields only, up to 64 levels and 100,000 controls.
Application values, including ``None``, ``False``, zero and the empty
string, are independent of the guard. For example, this stores a
mapped null when the filter matches.

.. code-block:: python

    await cache.invoke(key, Processors.conditional_put(Filters.always(), None))

Numeric property paths
----------------------

``Processors.increment`` and ``Processors.multiply`` treat a dotted string
as a path. They read the nested value and update the leaf on its parent
in one entry processor. For a JSON entry containing
``{"child": {"n": 2}, "child.n": 8}``, the following calls change the
nested number from 2 to 3 and then to 6. The literal key stays at 8.

.. code-block:: python

    current = await cache.invoke(key, Processors.increment("child.n", 1))
    previous = await cache.invoke(key, Processors.multiply("child.n", 2, post_multiplication=True))
    assert current == previous == 3

The default result is the new number. Use ``post_increment=True`` or
``post_multiplication=True`` for the previous number. Pass ``None`` as
the first argument for whole-value arithmetic. With POF, supply a boxed
operand such as ``pof.Int32(1)``.

**Migrating literal names.** Older Python clients treated the entire
dotted string as a single property. To keep that behavior, give the
processor an explicit extractor and updater.

.. code-block:: python

    from coherence.extractor import CompositeUpdater, UniversalExtractor, UniversalUpdater

    literal = CompositeUpdater(UniversalExtractor("child.n"), UniversalUpdater("child.n"))
    assert await cache.invoke(key, Processors.increment(literal, 1)) == 9

Empty or whitespace-only path segments fail locally. Supply entries
whose parent objects already exist. The processor does not create
missing parents. With a missing parent, Java can reject an increment
or return zero for a multiplication without updating the entry.

Selecting keys for a processor
------------------------------

Pass ``keys=set()`` to ``invoke_all`` to select no entries. After validating
the arguments, the client returns an empty asynchronous iterator without
dispatching a processor or invalidating near-cache entries. A nonempty
key set can include absent keys. Supply either keys or a filter. Omitting
both selects the entire cache.

When migrating an older v0 client, check
`issue 472 <https://github.com/oracle/coherence-py-client/issues/472>`_.
On affected versions, skip the invocation yourself for an empty set.

Examples
--------

The following example demonstrates various entry processing operations
against a `NamedMap`:

.. literalinclude:: ../examples/processors.py
    :language: python
    :emphasize-lines: 37, 44, 51, 57-58, 62
    :linenos:

* Line 37 - insert a new Hobbit into the `NamedMap`
* Line 44 - invoke an entry processor to update the age of the inserted Hobbit
* Line 51 - insert a second Hobbit into the `NamedMap`
* Lines 57 - 58 - Increment the ages of all Hobbits in the `NamedMap` by 10.  Store the keys of the updated Hobbits
* Line 62 - get all of the updated Hobbits to display

Versioned writes
----------------

Use ``Processors.versioned_put(value, allow_insert=True)`` to allow a
missing entry to be created. The same option applies to each proposal in
``Processors.versioned_put_all(values, allow_insert=True)``. Earlier JSON
clients sent the wrong field name for this option. A null result alone
cannot confirm insertion. Read the entry to check its current version.

Supply a non-null versioned value for every proposed update. Use
``return_current=True`` to get the current value on a version mismatch.
An empty proposal map changes no entries, but later processors in a chain
can still run. An empty outer ``keys=set()`` selects no entries at all.

Explicit JavaBean access
------------------------

When the service stores Java objects, pass a property manipulator to
select JavaBean getters and setters explicitly.

.. code-block:: python

    from coherence.processor import PropertyManipulator

    score = PropertyManipulator("Child.Score")
    updated = await cache.invoke(key, Processors.increment(score, 1))

This follows ``getChild()``, reads ``getScore()`` and writes ``setScore(...)``.
With ``use_is=True`` only the final getter changes to ``isScore()``. Each
parent must exist. Use property suffixes separated by dots without empty
segments, whitespace, commas or parentheses. POF requires a typed numeric
operand such as ``pof.Int32(1)``.

Extraction and indexing
-----------------------

``Processors.extract()`` uses the identity extractor. An extraction step
must retain a valid extractor even when nested in a larger chain. Missing
steps and known controls of the wrong kind are rejected before dispatch.
Use the same extractor or conditional index definition when adding and
removing an index. An index comparator remains optional.
