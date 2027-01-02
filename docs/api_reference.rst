..
   Copyright (c) 2022, 2026, Oracle and/or its affiliates.
   Licensed under the Universal Permissive License v 1.0 as shown at
   https://oss.oracle.com/licenses/upl.

Python Client API Reference for Oracle Coherence
================================================

NamedDeque
----------
.. autoclass:: coherence.NamedDeque
    :members:
    :inherited-members:

NamedQueue
----------
.. autoclass:: coherence.NamedQueue
    :members:

NamedTopic
----------
.. autoclass:: coherence.NamedTopic
    :members:
    :inherited-members:

Publisher
---------
.. autoclass:: coherence.Publisher
    :members:
    :inherited-members:

PublishResult
-------------
.. autoclass:: coherence.PublishResult
    :members:
    :inherited-members:

PublishStatus
-------------
.. autoclass:: coherence.PublishStatus
    :members:
    :inherited-members:

Subscriber
----------
.. autoclass:: coherence.Subscriber
    :members:
    :inherited-members:

TopicElement
------------
.. autoclass:: coherence.TopicElement
    :members:

CommitResult
------------
.. autoclass:: coherence.CommitResult
    :members:

CommitStatus
------------
.. autoclass:: coherence.CommitStatus
    :members:

TopicPosition
-------------
.. autoclass:: coherence.TopicPosition
    :members:
    :inherited-members:

Aggregators
-----------
.. autoclass:: coherence.Aggregators
    :members:

CacheOptions
------------
.. autoclass:: coherence.CacheOptions
    :members:

    .. automethod:: __init__

CacheStats
------------
.. autoclass:: coherence.CacheStats
    :members:

KeyView
-------
.. autoclass:: coherence.KeyView
    :members:
    :inherited-members:

CacheView
---------
.. autoclass:: coherence.CacheView
    :members:
    :inherited-members:

WritableView
------------
.. autoclass:: coherence.WritableView
    :members:
    :inherited-members:

ProposedView
------------
.. autoclass:: coherence.ProposedView
    :members:
    :inherited-members:

ViewWriteError
--------------
.. autoclass:: coherence.ViewWriteError
    :members:

ProjectedView
-------------
.. autoclass:: coherence.ProjectedView
    :members:
    :inherited-members:

ViewIndex
---------
.. autoclass:: coherence.ViewIndex
    :members:

ViewSubscription
----------------
.. autoclass:: coherence.ViewSubscription
    :members:

ViewChange
----------
.. autoclass:: coherence.ViewChange
    :members:

ViewChangeKind
--------------
.. autoclass:: coherence.ViewChangeKind
    :members:
    :undoc-members:

ViewCapacityError
-----------------
.. autoexception:: coherence.ViewCapacityError

ViewMetrics
-----------
.. autoclass:: coherence.ViewMetrics
    :members:

ViewStatus
----------
.. autoclass:: coherence.ViewStatus
    :members:

Comparator
----------
.. autoclass:: coherence.Comparator
    :members:

Extractors
----------
.. autoclass:: coherence.Extractors
    :members:

Filters
-------
.. autoclass:: coherence.Filters
    :members:

OrderedQueryPages
-----------------
.. autoclass:: coherence.OrderedQueryPages
    :members:

Cache capabilities
------------------
.. autoclass:: coherence.CacheCapability
    :members:

.. autoclass:: coherence.CacheOperation
    :members:

.. autoclass:: coherence.CapabilityState
    :members:

.. autoclass:: coherence.CapabilityError

.. autoclass:: coherence.CacheOperationOutcomeUnknown

QueryPager
----------
.. autoclass:: coherence.QueryPager
    :members:

QueryIterator
-------------
.. autoclass:: coherence.QueryIterator
    :members:

MapEntry
--------
.. autoclass:: coherence.MapEntry
    :show-inheritance:
    :members:

MapEvent
-----------
.. autoclass:: coherence.event.MapEvent
    :show-inheritance:
    :members:

MapListener
-----------
.. autoclass:: coherence.event.MapListener
    :show-inheritance:
    :members:

    .. automethod:: __init__

ProjectedEvent
--------------
.. autoclass:: coherence.ProjectedEvent
    :members:

ProjectionSubscription
----------------------
.. autoclass:: coherence.ProjectionSubscription
    :members:

NamedCache
----------
.. autoclass:: coherence.NamedCache
    :show-inheritance:
    :members:

NamedMap
--------
.. autoclass:: coherence.NamedMap
    :show-inheritance:
    :members:

NearReader
----------
.. autoclass:: coherence.NearReader
    :members:

NearCacheOptions
----------------
.. autoclass:: coherence.NearCacheOptions
    :members:

    .. automethod:: __init__

Options
-------
.. autoclass:: coherence.Options
    :show-inheritance:
    :members:

    .. automethod:: __init__

Processors
----------
.. autoclass:: coherence.Processors
    :members:

Session
-------
.. autoclass:: coherence.Session
    :show-inheritance:
    :members:

    .. automethod:: __init__

TlsOptions
----------
.. autoclass:: coherence.TlsOptions
    :show-inheritance:
    :members:

    .. automethod:: __init__

Modules
-------
.. toctree::
   :maxdepth: 3
   :titlesonly:

   api_reference/ai.rst
   api_reference/aggregator.rst
   api_reference/comparator.rst
   api_reference/event.rst
   api_reference/extractor.rst
   api_reference/filter.rst
   api_reference/processor.rst
