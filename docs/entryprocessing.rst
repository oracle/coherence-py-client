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

.. code-block:: python

    reads = Processors.extract("name").and_then(Processors.extract("age"))
    update = reads.and_then(Processors.update("age", 42))

    # Only the second invocation changes the entry.
    name, age = await cache.invoke(key, reads)
    name, old_age, updated = await cache.invoke(key, update)

Each step contributes one result in order. Appending a composite as a
step keeps its results nested. If older code calls ``chain.and_then(step)``
for its side effect, change it to ``chain = chain.and_then(step)``.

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
