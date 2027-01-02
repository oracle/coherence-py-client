# Copyright (c) 2022, 2027, Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

from __future__ import annotations

__version__ = "2.0.4"

import contextvars
import logging
from typing import Final

# expose these symbols in top-level namespace
from ._expiry import CacheServiceInfo as CacheServiceInfo
from ._expiry import VerifiedV1Expiry as VerifiedV1Expiry
from ._extend_trace import extend_trace as extend_trace
from ._repair import ViewCapacityError as ViewCapacityError
from ._view_write import ViewWriteError as ViewWriteError
from ._view_write import ViewWriteResult as ViewWriteResult
from .aggregator import Aggregators as Aggregators
from .bundle import ReadBundler as ReadBundler
from .bundle import ReadResult as ReadResult
from .capabilities import CacheCapability as CacheCapability
from .capabilities import CacheOperation as CacheOperation
from .capabilities import CacheOperationOutcomeUnknown as CacheOperationOutcomeUnknown
from .capabilities import CapabilityError as CapabilityError
from .capabilities import CapabilityState as CapabilityState
from .client import CacheOptions as CacheOptions
from .client import EncodedCache as EncodedCache
from .client import NamedCache as NamedCache
from .client import NamedMap as NamedMap
from .client import OperationNotSupportedError as OperationNotSupportedError
from .client import Options as Options
from .client import Session as Session
from .client import TlsOptions as TlsOptions
from .client import request_timeout as request_timeout
from .comparator import Comparator as Comparator
from .continuous import ContinuousAggregation as ContinuousAggregation
from .entry import MapEntry as MapEntry
from .event import ProjectedEvent as ProjectedEvent
from .event import ProjectionSubscription as ProjectionSubscription
from .extractor import Extractors as Extractors
from .filter import EventOrigin as EventOrigin
from .filter import Filters as Filters
from .local_cache import CacheStats as CacheStats
from .local_cache import NearCacheOptions as NearCacheOptions
from .near import NearReader as NearReader
from .ordered_pages import OrderedQueryPages as OrderedQueryPages
from .pof import PofFrame as PofFrame
from .processor import Processors as Processors
from .query import QueryPager as QueryPager
from .queue import NamedDeque as NamedDeque
from .queue import NamedQueue as NamedQueue
from .queue import QueueLifecycleEvent as QueueLifecycleEvent
from .topic import CommitResult as CommitResult
from .topic import CommitStatus as CommitStatus
from .topic import NamedTopic as NamedTopic
from .topic import Publisher as Publisher
from .topic import PublishResult as PublishResult
from .topic import PublishStatus as PublishStatus
from .topic import SeekResult as SeekResult
from .topic import Subscriber as Subscriber
from .topic import TopicElement as TopicElement
from .topic import TopicLifecycleEvent as TopicLifecycleEvent
from .topic import TopicPosition as TopicPosition
from .transport import ExtendOptions as ExtendOptions
from .transport import ExtendTLS as ExtendTLS
from .transport import KeyAssociation as KeyAssociation
from .transport import SessionCapabilities as SessionCapabilities
from .transport import Transport as Transport
from .transport import VerifiedExtendQueue as VerifiedExtendQueue
from .util import QueryIterator as QueryIterator
from .view import CacheView as CacheView
from .view import KeyView as KeyView
from .view import ProjectedView as ProjectedView
from .view import ProposedView as ProposedView
from .view import ViewIndex as ViewIndex
from .view import ViewMetrics as ViewMetrics
from .view import ViewRange as ViewRange
from .view import ViewStatus as ViewStatus
from .view import WritableView as WritableView
from .view_changes import ViewChange as ViewChange
from .view_changes import ViewChangeKind as ViewChangeKind
from .view_changes import ViewSubscription as ViewSubscription
from .write_bundle import WriteBundler as WriteBundler
from .write_bundle import WriteOutcomeUnknown as WriteOutcomeUnknown

# default logging configuration for coherence
handler: logging.StreamHandler = logging.StreamHandler()  # type: ignore
handler.setFormatter(logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s"))

_TIMEOUT_CONTEXT_VAR: Final[contextvars.ContextVar[float]] = contextvars.ContextVar("coherence-request-timeout")

COH_LOG = logging.getLogger("coherence")
COH_LOG.setLevel(logging.INFO)
COH_LOG.addHandler(handler)
