# Copyright (c) 2022, 2026, Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

from __future__ import annotations

from abc import ABC
from dataclasses import dataclass
from decimal import Decimal
from enum import Enum
from typing import Any, Dict, Generic, List, Optional, TypeVar, Union

from typing_extensions import TypeAlias

from ._pof import Float64, Int64, UnsupportedType
from ._priority import Schedule as Schedule
from ._priority import Timeout as Timeout
from .comparator import Comparator, InverseComparator, SafeComparator, _validate_value_comparator
from .extractor import ExtractorExpression, Extractors, MultiExtractor, ValueExtractor
from .filter import Filter
from .serialization import proxy

E = TypeVar("E")
G = TypeVar("G")
K = TypeVar("K")
R = TypeVar("R")
T = TypeVar("T")
V = TypeVar("V")

ReducerResult: TypeAlias = Dict[K, Union[Any, List[Any]]]


class EntryAggregator(ABC, Generic[R]):
    """An EntryAggregator represents processing that can be directed to occur against some subset of the entries in
    n cache, resulting in an aggregated result. Common examples of aggregation include functions such as min(),
    max() and avg(). However, the concept of aggregation applies to any process that needs to evaluate a group of
    entries to come up with a single answer."""

    def __init__(self, extractor_or_property: Optional[ExtractorExpression[T, E]] = None):
        """
        Construct an AbstractAggregator that will aggregate values extracted from the cache entries.

        :param extractor_or_property: the extractor that provides values to aggregate or the name of the method that
            could be invoked via Java reflection and that returns values to aggregate; this parameter can also be a
            dot-delimited sequence of method names which would result in an aggregator based on the
            :class:`coherence.extractor.ChainedExtractor` that is based on an array of corresponding
            :class:`coherence.extractor.UniversalExtractor` objects; must not be `None`
        """
        super().__init__()
        if extractor_or_property is not None:
            if isinstance(extractor_or_property, ValueExtractor):
                self.extractor = extractor_or_property
            else:
                self.extractor = Extractors.extract(extractor_or_property)

    def and_then(self, aggregator: EntryAggregator[R]) -> EntryAggregator[List[R]]:
        """
        Returns a :class:`coherence.aggregator.CompositeAggregator` comprised of this and the provided aggregator.

        :param aggregator: the next aggregator
        :return: a :class:`coherence.aggregator.CompositeAggregator` comprised of this and the provided aggregator
        """
        return CompositeAggregator[R]([self, aggregator])


class AbstractComparableAggregator(EntryAggregator[R]):
    """Compare non-null extracted values in natural order or with a server comparator."""

    comparator: Comparator | None = None

    def __init__(self, extractor_or_property: ExtractorExpression[T, E], comparator: Comparator | None = None) -> None:
        """
        :param extractor_or_property: extractor or property that supplies the values to compare
        :param comparator: optional ordering of the extracted values
        """
        if comparator is not None and not isinstance(extractor_or_property, (str, ValueExtractor)):
            raise TypeError("Expected an extractor or property name")
        super().__init__(extractor_or_property)
        if comparator is not None:
            _validate_value_comparator(comparator)
            # Keep the original natural-order JSON shape with no comparator field.
            self.comparator = comparator


class AbstractDoubleAggregator(EntryAggregator[Decimal]):
    """Base for the original decimal sum and average aggregators.

    Java converts primitive inputs through double precision. The result is
    a ``Decimal``, or ``None`` when no non-null inputs qualify.
    """

    def __init__(self, extractor_or_property: ExtractorExpression[T, E]):
        """
        Construct an AbstractDoubleAggregator that will aggregate numeric values extracted from the cache entries.

        :param extractor_or_property: the extractor that provides values to aggregate or the name of the method that
            could be invoked via Java reflection and that returns values to aggregate; this parameter can also be a
            dot-delimited sequence of method names which would result in an aggregator based on the
            :class:`coherence.extractor.ChainedExtractor` that is based on an array of corresponding
            :class:`coherence.extractor.UniversalExtractor` objects; must not be `None`
        """
        super().__init__(extractor_or_property)


class _PofNumericAggregator(EntryAggregator[R]):
    """POF numeric operations without stock Java JSON aliases."""

    def __init__(self, extractor_or_property: ExtractorExpression[T, E]):
        if not isinstance(extractor_or_property, (str, ValueExtractor)):
            raise TypeError("Expected an extractor or property name")
        super().__init__(extractor_or_property)


class DecimalMinAggregator(_PofNumericAggregator[Decimal]):
    """Return the least numeric value after Java BigDecimal conversion."""


class DecimalMaxAggregator(_PofNumericAggregator[Decimal]):
    """Return the greatest numeric value after Java BigDecimal conversion."""


class _PrimitiveNumericAggregator(_PofNumericAggregator[R]):
    """Explicit arithmetic with JSON aliases on qualified Java deployments."""

    def __init__(self, extractor_or_property: ExtractorExpression[T, E]):
        super().__init__(extractor_or_property)
        self.parallel = False


@proxy("aggregator.LongSum")
class LongSumAggregator(_PrimitiveNumericAggregator[int | Int64]):
    """Sum Java long values with signed 64-bit wraparound."""


@proxy("aggregator.LongMin")
class LongMinAggregator(_PrimitiveNumericAggregator[int | Int64]):
    """Return the minimum after Java long conversion."""


@proxy("aggregator.LongMax")
class LongMaxAggregator(_PrimitiveNumericAggregator[int | Int64]):
    """Return the maximum after Java long conversion."""


@proxy("aggregator.DoubleSum")
class DoubleSumAggregator(_PrimitiveNumericAggregator[float | Float64]):
    """Sum Java double values."""


@proxy("aggregator.DoubleAverage")
class DoubleAverageAggregator(_PrimitiveNumericAggregator[float | Float64]):
    """Average Java double values."""


@proxy("aggregator.DoubleMin")
class DoubleMinAggregator(_PrimitiveNumericAggregator[float | Float64]):
    """Return the minimum after Java double conversion."""


@proxy("aggregator.DoubleMax")
class DoubleMaxAggregator(_PrimitiveNumericAggregator[float | Float64]):
    """Return the maximum after Java double conversion."""


@proxy("aggregator.CompositeAggregator")
class CompositeAggregator(EntryAggregator[List[R]]):
    """`CompositeAggregator` provides an ability to execute a collection of aggregators against the same subset of
    the entries in a Map, resulting in a list of corresponding aggregation results. The size of the returned list
    will always be equal to the length of the aggregators list."""

    def __init__(self, aggregators: list[EntryAggregator[R]]):
        """
        Construct a CompositeAggregator based on a specified :class:`coherence.aggregator.EntryAggregator` list.

        :param aggregators: an array of :class:`coherence.aggregator.EntryAggregator` objects; may not be `None`
        """
        super().__init__()
        if aggregators is not None:
            self.aggregators = list(aggregators)
        else:
            raise ValueError("no aggregators provided")


@proxy("aggregator.ComparableMax")
class MaxAggregator(AbstractComparableAggregator[R]):
    """Return the greatest non-null extracted value under the supplied ordering, or None."""


@proxy("aggregator.ComparableMin")
class MinAggregator(AbstractComparableAggregator[R]):
    """Return the least non-null extracted value under the supplied ordering, or None."""


@proxy("aggregator.BigDecimalSum")
class SumAggregator(AbstractDoubleAggregator):
    """Calculates a sum for values of any numeric type extracted from a set of entries in a Map in a form of a
    numeric value.

    If the set of entries is empty, a 'None' result is returned."""

    def __init__(self, extractor_or_property: ExtractorExpression[T, E]):
        """
        Constructs a new `SumAggregator`.

        :param extractor_or_property: the extractor that provides values to aggregate or the name of the method that
            could be invoked via Java reflection and that returns values to aggregate; this parameter can also be a
            dot-delimited sequence of method names which would result in an aggregator based on the
            :class:`coherence.extractor.ChainedExtractor` that is based on an array of corresponding
            :class:`coherence.extractor.UniversalExtractor` objects; must not be `None`
        """
        super().__init__(extractor_or_property)


@proxy("aggregator.BigDecimalAverage")
class AverageAggregator(AbstractDoubleAggregator):
    """Calculates an average for values of any numeric type extracted from a set of entries in a Map in a form of a
    numerical value. All the extracted objects will be treated as numerical values. If the set of entries is empty,
    a `None` result is returned."""

    def __init__(self, extractor_or_property: ExtractorExpression[T, E]):
        """
        Construct an `AverageAggregator` that will sum numeric values extracted from the cache entries.

        :param extractor_or_property: the extractor that provides values to aggregate or the name of the method that
            could be invoked via Java reflection and that returns values to aggregate; this parameter can also be a
            dot-delimited sequence of method names which would result in an aggregator based on the
            :class:`coherence.extractor.ChainedExtractor` that is based on an array of corresponding
            :class:`coherence.extractor.UniversalExtractor` objects; must not be `None`
        """
        super().__init__(extractor_or_property)


@proxy("aggregator.Count")
class CountAggregator(EntryAggregator[int]):
    """Calculates a number of values in an entry set."""

    def __init__(self) -> None:
        """
        Constructs a new `CountAggregator`.
        """
        super().__init__()


@proxy("aggregator.DistinctValues")
class DistinctValuesAggregator(EntryAggregator[R]):
    """Return the set of unique values extracted from a set of entries in a Map. If the set of entries is empty,
    an empty array is returned.

    This aggregator could be used in combination with :class:`coherence.extractor.UniversalExtractor` allowing to
    collect all unique combinations (tuples) of a given set of attributes.

    The DistinctValues aggregator covers a simple case of a more generic aggregation pattern implemented by the
    `GroupAggregator`, which in addition to collecting all distinct values or tuples, runs an aggregation against
    each distinct entry set (group)."""

    def __init__(self, extractor_or_property: ExtractorExpression[T, E]):
        """
        Construct a DistinctValuesAggregator that will aggregate numeric values extracted from the cache entries.

        :param extractor_or_property: the extractor that provides values to aggregate or the name of the method that
            could be invoked via Java reflection and that returns values to aggregate; this parameter can also be a
            dot-delimited sequence of method names which would result in an aggregator based on the
            :class:`coherence.extractor.ChainedExtractor` that is based on an array of corresponding
            :class:`coherence.extractor.UniversalExtractor` objects; must not be `None`
        """
        super().__init__(extractor_or_property)


@proxy("aggregator.TopNAggregator")
class TopAggregator(Generic[E, R], EntryAggregator[List[R]]):
    """`TopAggregator` aggregates the top *N* extracted values into an array.  The extracted values must not be
    `None`, but do not need to be unique."""

    def __init__(
        self,
        number: int = 0,
        inverse: bool = False,
        extractor: ValueExtractor[Any, Any] = Extractors.identity(),
        comparator: Optional[Comparator] = None,
        property_name: Optional[str] = None,
    ):
        """
        Constructs a new `TopAggregator`.

        :param number: the maximum number of results to include in the aggregation result.
        :param inverse: Result order.  By default, results will be ordered in descending order.
        :param extractor: The extractor to obtain the values to aggregate.  If not explicitly set, this will default
            to an :class:`coherence.extractor.IdentityExtractor`.
        :param comparator: The :class:`coherence.comparator.Comparator` to apply against the extracted values.
        :param property_name:  The property that results will be ordered by.
        """
        super().__init__()
        self.results = number
        self.inverse = inverse
        self.extractor = extractor
        self.comparator = comparator
        self.property = property_name

    def order_by(self, property_name: str) -> TopAggregator[E, R]:
        """
        Order the results based on the values of the specified property.

        :param property_name: the property name
        :return: an instance of :class:`coherence.aggregator.TopAggregator`
        """
        self.property = property_name
        self.comparator = InverseComparator(property_name) if self.inverse else SafeComparator(property_name)
        return self

    @property
    def ascending(self) -> TopAggregator[E, R]:
        """
        Sort the returned values in ascending order.

        :return: an instance of :class:`coherence.aggregator.TopAggregator`
        """
        if self.property is not None:
            self.inverse = True
            self.comparator = InverseComparator(self.property)
        return self

    @property
    def descending(self) -> TopAggregator[E, R]:
        """
        Sort the returned values in descending order.

        :return: an instance of :class:`coherence.aggregator.TopAggregator`
        """
        if self.property is not None:
            self.inverse = False
            self.comparator = SafeComparator(self.property)
        return self

    def extract(self, property_name: str) -> TopAggregator[E, R]:
        """
        The property name of the value to extract.

        :param property_name: the property name
        :return:
        """
        self.extractor = Extractors.extract(property_name)
        return self


def _validate_group_label(label: MultiExtractor) -> None:
    if len(label.extractors) < 2 or any(
        not isinstance(x, ValueExtractor) or isinstance(x, MultiExtractor) for x in label.extractors
    ):
        raise ValueError("Expected at least two individual group extractors")


@proxy("aggregator.GroupAggregator")
class GroupAggregator(EntryAggregator[R]):
    """The `GroupAggregator` provides an ability to split a subset of entries in a Map into a collection of
    non-intersecting subsets and then aggregate them separately and independently. The splitting (grouping) is
    performed using the results of the underlying :class:`coherence.extractor.UniversalExtractor` in such a way that
    two entries will belong to the same group if and only if the result of the corresponding extract call produces
    the same value or tuple (list of values). After the entries are split into the groups, the underlying aggregator
    is applied separately to each group. The result of the aggregation by the` GroupAggregator` is a Map that has
    distinct values (or tuples) as keys and results of the individual aggregation as values. Additionally,
    those results could be further reduced using an optional :class:`coherence.filter.Filter` object.

    Informally speaking, this aggregator is analogous to the SQL `group by` and `having` clauses. Note that the
    `having` Filter is applied independently on each server against the partial aggregation results; this generally
    implies that data affinity is required to ensure that all required data used to generate a given result exists
    within a single cache partition. In other words, the `group by` predicate should not span multiple partitions if
    the `having` clause is used.

    The `GroupAggregator` is somewhat similar to the DistinctValues aggregator, which returns back a list of distinct
    values (tuples) without performing any additional aggregation work."""

    def __init__(
        self,
        extractor_or_property: ExtractorExpression[T, E],
        aggregator: EntryAggregator[Any],
        filter: Optional[Filter] = None,
    ):
        """
        Construct a `GroupAggregator` based on a specified :class:`coherence.extractor.ValueExtractor` and underlying
        :class:`coherence.aggregator.EntryAggregator`.

        :param extractor_or_property:  a :class:`coherence.extractor.ValueExtractor` object that is used to split
         entries into non-intersecting subsets; may not be `None`. This parameter can also be a dot-delimited sequence
         of method names which would result in an aggregator based on the :class:`coherence.extractor.ChainedExtractor`
         that is based on an array of corresponding :class:`coherence.extractor.UniversalExtractor` objects; may not be
         `NONE`

        :param aggregator:   an EntryAggregator object; may not be null
        :param filter: an optional Filter object used to filter out results
         of individual group aggregation results
        """
        super().__init__(extractor_or_property)
        if aggregator is not None:
            self.aggregator = aggregator
        else:
            raise ValueError("no aggregator provided")
        self.filter = filter


@proxy("aggregator.PriorityAggregator")
class PriorityAggregator(Generic[R], EntryAggregator[R]):
    """A `PriorityAggregator` is used to explicitly control the scheduling priority and timeouts for execution of
    EntryAggregator-based methods.

    For example, lets assume that there is an `Orders` cache that belongs to a partitioned cache service configured
    with a *request-timeout* and *task-timeout* of 5 seconds. Also assume that we are willing to wait longer for a
    particular aggregation request that scans the entire cache. Then we could override the default timeout values by
    using the PriorityAggregator as follows::

        sumAggr = SumAggregator("cost")
        priorityAgg = PriorityAggregator(sumAggr)
        priorityAgg.executionTimeout = Timeout.NONE
        priorityAgg.requestTimeout = Timeout.NONE
        cacheOrders.aggregate(aFilter, priorityAgg)

    This is an advanced feature which should be used judiciously."""

    def __init__(
        self,
        aggregator: EntryAggregator[R],
        execution_timeout: int = Timeout.DEFAULT,
        request_timeout: int = Timeout.DEFAULT,
        scheduling_priority: Schedule = Schedule.STANDARD,
    ):
        """
        Construct a new `PriorityAggregator`.

        :param aggregator: The wrapped :class:`coherence.aggregator.EntryAggregator`.
        :param execution_timeout: The task execution timeout value.
        :param request_timeout: The request timeout value.
        :param scheduling_priority: The scheduling priority.
        """
        super().__init__()
        self.aggregator = aggregator
        self._execution_timeout = execution_timeout
        self._request_timeout = request_timeout
        self._scheduling_priority = scheduling_priority

    @property
    def scheduling_priority(self) -> Schedule:
        """
        Return the scheduling priority or, if not explicitly set, the default is
        :class:`coherence.aggregator.Schedule.STANDARD`

        :return: the scheduling priority
        """
        return self._scheduling_priority

    @scheduling_priority.setter
    def scheduling_priority(self, scheduling_priority: Schedule) -> None:
        """
        Set the scheduling priority.

        :param scheduling_priority: the scheduling priority.
        """
        self._scheduling_priority = scheduling_priority

    @property
    def execution_timeout_in_millis(self) -> int:
        """
        Return the execution timeout in milliseconds.

        :return: the execution timeout
        """
        return self._execution_timeout

    @execution_timeout_in_millis.setter
    def execution_timeout_in_millis(self, execution_timeout: int) -> None:
        """
        Set the execution timeout in milliseconds.

        :param execution_timeout: the new execution timeout in milliseconds
        """
        self._execution_timeout = execution_timeout

    @property
    def request_timeout_in_millis(self) -> int:
        """
        Return the request timeout in milliseconds.

        :return: the request timeout
        """
        return self._request_timeout

    @request_timeout_in_millis.setter
    def request_timeout_in_millis(self, request_timeout: int) -> None:
        """
        Set the request timeout in milliseconds.

        :param request_timeout: the new request timeout in milliseconds
        """
        self._request_timeout = request_timeout


@proxy("aggregator.ScriptAggregator")
class ScriptAggregator(Generic[R], EntryAggregator[R]):
    """ScriptAggregator is a :class:`coherence.aggregator.EntryAggregator` that wraps a script written in one of the
    languages supported by Graal VM."""

    def __init__(self, language: str, script_name: str, characteristics: int = 0, *args: Any):
        """
        Create a :class:`coherence.aggregator.EntryAggregator` that wraps the specified script.

        :param language: The language with which the script is written in.
        :param script_name: The name of the :class:`coherence.aggregator.EntryAggregator` that needs to be evaluated.
        :param characteristics: Present only for serialization purposes.
        :param args: The arguments to be passed to the script for evaluation
        """
        super().__init__()
        self.language = language
        self.name = script_name
        self.args = list()
        for arg in args:
            self.args.append(arg)
        self.characteristics = characteristics


class RecordType(Enum):
    EXPLAIN = 0
    """Produce an object that contains an estimated cost of the query execution."""

    TRACE = 1
    """Produce an object that contains the actual cost of the query execution."""


@dataclass(frozen=True, slots=True)
class IndexLookupRecord:
    """Extractor and optional server index description for one lookup."""

    extractor: str
    index: str | None
    ordered: bool


@dataclass(frozen=True, slots=True)
class QueryStep:
    """One query operation, including its index lookups and nested operations."""

    filter: str
    efficiency: int
    key_set_size_pre: int
    key_set_size_post: int
    duration_millis: int
    index_lookup_records: tuple[IndexLookupRecord, ...]
    sub_steps: tuple[QueryStep, ...]


@dataclass(frozen=True, slots=True)
class QueryPartial:
    """Steps covering a set of partitions. A partial can span several members."""

    partition_count: int
    partitions: frozenset[int]
    steps: tuple[QueryStep, ...]


@dataclass(frozen=True, slots=True)
class QueryRecord:
    """Native POF query plan. Only TRACE reports actual candidate counts."""

    type: RecordType
    results: tuple[QueryPartial, ...]


@proxy("aggregator.QueryRecorder")
class QueryRecorder(EntryAggregator[QueryRecord | dict[str, Any]]):
    """Record a filtered query's estimated cost (EXPLAIN) or execution (TRACE).

    POF sessions return a QueryRecord. JSON sessions return the existing
    dictionary representation.
    """

    EXPLAIN: str = "EXPLAIN"
    """String constant for serialization purposes."""

    TRACE: str = "TRACE"
    """String constant for serialization purposes."""

    def __init__(self, query_type: RecordType):
        """
        Construct a new `QueryRecorder`.

        :param query_type: the type for this aggregator
        """
        super().__init__()
        self.type = QueryRecorder.get_type(query_type)

    def _record_type(self) -> RecordType:
        for mode in RecordType:
            if self.type == {"enum": mode.name}:
                return mode
        raise UnsupportedType("Expected a POF QueryRecorder with EXPLAIN or TRACE")

    @classmethod
    def get_type(cls, query_type: RecordType) -> dict[str, str]:
        if query_type == RecordType.EXPLAIN:
            return {"enum": cls.EXPLAIN}
        elif query_type == RecordType.TRACE:
            return {"enum": cls.TRACE}


@proxy("aggregator.ReducerAggregator")
class ReducerAggregator(EntryAggregator[R]):
    """The `ReducerAggregator` is used to implement functionality similar to :class:`coherence.client.NamedMap.getAll(
    )` API.  Instead of returning the complete set of values, it will return a portion of value attributes based on
    the provided :class:`coherence.extractor.ValueExtractor`.

    This aggregator could be used in combination with {@link MultiExtractor} allowing one to collect tuples that are
    a subset of the attributes of each object stored in the cache."""

    def __init__(self, extractor_or_property: ExtractorExpression[T, E]):
        """
        Creates a new `ReducerAggregator`.

        :param extractor_or_property: the extractor that provides values to aggregate or the name of the method that
            could be invoked via Java reflection and that returns values to aggregate; this parameter can also be a
            dot-delimited sequence of method names which would result in an aggregator based on the
            :class:`coherence.extractor.ChainedExtractor` that is based on an array of corresponding
            :class:`coherence.extractor.UniversalExtractor` objects; must not be `None`
        """
        super().__init__(extractor_or_property)


class Aggregators:
    """Simple Aggregator DSL.

    The methods in this class are for the most part simple factory methods for various
    :class:`coherence.aggregator.EntryAggregator`  classes, but in some cases provide additional type safety. They
    also tend to make the code more readable, especially if imported statically, so their use is strongly encouraged
    in lieu of direct construction of :class:`coherence.aggregator.EntryAggregator`  classes."""

    @staticmethod
    def max(
        extractor_or_property: ExtractorExpression[T, E], comparator: Comparator | None = None
    ) -> EntryAggregator[R]:
        """
        Return the greatest non-null extracted value, or None when no value qualifies.

        :param extractor_or_property: extractor or property name
        :param comparator: server comparator applied to extracted values, defaulting to natural order
        """
        return MaxAggregator(extractor_or_property, comparator)

    @staticmethod
    def min(
        extractor_or_property: ExtractorExpression[T, E], comparator: Comparator | None = None
    ) -> EntryAggregator[R]:
        """
        Return the least non-null extracted value, or None when no value qualifies.

        :param extractor_or_property: extractor or property name
        :param comparator: server comparator applied to extracted values, defaulting to natural order
        """
        return MinAggregator(extractor_or_property, comparator)

    @staticmethod
    def decimal_min(extractor_or_property: ExtractorExpression[T, E]) -> EntryAggregator[Decimal]:
        """Return the least number as a ``Decimal``, or ``None`` for no numbers. Requires POF.

        Java compares BigDecimal values after numeric conversion. Use ``pof.BigDecimal``
        cache values to avoid conversion of primitive numbers through double precision.
        """
        return DecimalMinAggregator(extractor_or_property)

    @staticmethod
    def decimal_max(extractor_or_property: ExtractorExpression[T, E]) -> EntryAggregator[Decimal]:
        """Return the greatest number as a ``Decimal``, or ``None`` for no numbers. Requires POF.

        Java compares BigDecimal values after numeric conversion. Use ``pof.BigDecimal``
        cache values to avoid conversion of primitive numbers through double precision.
        """
        return DecimalMaxAggregator(extractor_or_property)

    @staticmethod
    def long_sum(extractor_or_property: ExtractorExpression[T, E]) -> EntryAggregator[int | Int64]:
        """Sum Java long values with signed 64-bit wraparound.

        Returns ``int`` in JSON, ``Int64`` in POF, or ``None``."""
        return LongSumAggregator(extractor_or_property)

    @staticmethod
    def long_min(extractor_or_property: ExtractorExpression[T, E]) -> EntryAggregator[int | Int64]:
        """Return the minimum after Java long conversion. Returns ``int`` in JSON, ``Int64`` in POF, or ``None``."""
        return LongMinAggregator(extractor_or_property)

    @staticmethod
    def long_max(extractor_or_property: ExtractorExpression[T, E]) -> EntryAggregator[int | Int64]:
        """Return the maximum after Java long conversion. Returns ``int`` in JSON, ``Int64`` in POF, or ``None``."""
        return LongMaxAggregator(extractor_or_property)

    @staticmethod
    def double_sum(extractor_or_property: ExtractorExpression[T, E]) -> EntryAggregator[float | Float64]:
        """Sum Java double values. Returns ``float`` in JSON, ``Float64`` in POF, or ``None``."""
        return DoubleSumAggregator(extractor_or_property)

    @staticmethod
    def double_average(extractor_or_property: ExtractorExpression[T, E]) -> EntryAggregator[float | Float64]:
        """Average Java double values. Returns ``float`` in JSON, ``Float64`` in POF, or ``None``."""
        return DoubleAverageAggregator(extractor_or_property)

    @staticmethod
    def double_min(extractor_or_property: ExtractorExpression[T, E]) -> EntryAggregator[float | Float64]:
        """Return the minimum after Java double conversion.

        Returns ``float`` in JSON, ``Float64`` in POF, or ``None``."""
        return DoubleMinAggregator(extractor_or_property)

    @staticmethod
    def double_max(extractor_or_property: ExtractorExpression[T, E]) -> EntryAggregator[float | Float64]:
        """Return the maximum after Java double conversion.

        Returns ``float`` in JSON, ``Float64`` in POF, or ``None``."""
        return DoubleMaxAggregator(extractor_or_property)

    @staticmethod
    def sum(extractor_or_property: ExtractorExpression[T, E]) -> EntryAggregator[Decimal]:
        """
        Return an aggregator that calculates a sum of the numeric values extracted from a set of entries in a Map.

        :param extractor_or_property: the extractor or method/property name to provide values for aggregation
        :return: an aggregator that calculates a sum of the numeric values extracted from a set of entries in a Map.
        """
        return SumAggregator(extractor_or_property)

    @staticmethod
    def average(extractor_or_property: ExtractorExpression[T, E]) -> EntryAggregator[Decimal]:
        """
        Return an aggregator that calculates an average of the numeric values extracted from a set of entries in a Map.

        :param extractor_or_property: the extractor or method/property name to provide values for aggregation
        :return: an aggregator that calculates an average of the numeric values extracted from a
                 set of entries in a Map.
        """
        return AverageAggregator(extractor_or_property)

    @staticmethod
    def distinct(extractor_or_property: ExtractorExpression[T, E]) -> EntryAggregator[List[R]]:
        """
        Return an aggregator that calculates the set of distinct values from the entries in a Map.

        :param extractor_or_property: the extractor or method/property name to provide values for aggregation
        :return: an aggregator that calculates the set of distinct values from the entries in a Map.
        """
        return DistinctValuesAggregator(extractor_or_property)

    @staticmethod
    def count() -> EntryAggregator[int]:
        """
        Return an aggregator that calculates a number of values in an entry set.

        :return: an aggregator that calculates a number of values in an entry set.
        """
        return CountAggregator()

    @staticmethod
    def top(count: int) -> TopAggregator[Any, Any]:
        """
        Return an aggregator that aggregates the top *N* extracted values into an array.

        :param count: the maximum number of results to include in the aggregation result
        :return: an aggregator that aggregates the top *N* extracted values into an array.
        """
        return TopAggregator(count)

    @staticmethod
    def top_values_by(
        extractor: ExtractorExpression[Any, E], comparator: Comparator, count: int
    ) -> EntryAggregator[list[E]]:
        """Return up to count extracted values, greatest first under the supplied comparator."""
        if type(count) is not int or not 1 <= count < 2**31:
            raise ValueError("Expected a positive signed 32-bit count")
        _validate_value_comparator(comparator)
        projection = Extractors.extract(extractor) if isinstance(extractor, str) else extractor
        if not isinstance(projection, ValueExtractor):
            raise TypeError("Expected a value extractor")
        return TopAggregator(count, extractor=projection, comparator=comparator)

    @staticmethod
    def group_by_multi(
        aggregator: EntryAggregator[R], *components: ExtractorExpression[Any, Any]
    ) -> EntryAggregator[list[tuple[tuple[Any, ...], R]]]:
        """Group by two or more ordered components. Each row holds a tuple label and its aggregate."""
        if not isinstance(aggregator, EntryAggregator):
            raise TypeError("Expected a group aggregator")
        extractor = MultiExtractor([Extractors.extract(x) if isinstance(x, str) else x for x in components])
        _validate_group_label(extractor)
        return GroupAggregator(extractor, aggregator)

    @staticmethod
    def group_by(
        extractor_or_property: ExtractorExpression[T, E],
        aggregator: EntryAggregator[Any],
        filter: Optional[Filter] = None,
    ) -> EntryAggregator[Dict[G, T]]:
        """
        Return a :class:`coherence.aggregator.GroupAggregator` based on a specified property or method name(s) and an
        :class:`coherence.aggregator.EntryAggregator`.

        Use ``group_by_multi`` for typed compound rows. A multi-extractor here also returns
        rows, while a single extractor returns a dictionary.

        :param extractor_or_property: the extractor or method/property name to provide values for aggregation
        :param aggregator: the underlying :class:`coherence.aggregator.EntryAggregator`
        :param filter: an optional :class:`coherence.filter.Filter` object used to filter out results
          of individual group aggregation results
        :return: a :class:`coherence.aggregator.GroupAggregator` based on a specified property or method name(s) and an
          :class:`coherence.aggregator.EntryAggregator`.
        """
        return GroupAggregator(extractor_or_property, aggregator, filter)

    @staticmethod
    def priority(
        aggregator: EntryAggregator[R],
        execution_timeout: Timeout = Timeout.DEFAULT,
        request_timeout: Timeout = Timeout.DEFAULT,
        scheduling_priority: Schedule = Schedule.STANDARD,
    ) -> EntryAggregator[R]:
        """
        Return a new :class:`coherence.aggregator.PriorityAggregator` to control scheduling priority of an aggregation
        operation.

        :param aggregator: the underlying :class:`coherence.aggregator.EntryAggregator`
        :param execution_timeout: the execution :class:`coherence.aggregator.Timeout`
        :param request_timeout: the request :class:`coherence.aggregator.Timeout`
        :param scheduling_priority: the :class:`coherence.aggregator.Schedule` priority
        :return: a new :class:`coherence.aggregator.PriorityAggregator` to control scheduling priority of an aggregation
         operation.
        """
        return PriorityAggregator(aggregator, execution_timeout, request_timeout, scheduling_priority)

    @staticmethod
    def script(language: str, script_name: str, characteristics: int = 0, *args: Any) -> EntryAggregator[R]:
        """
        Return an aggregator that is implemented in a script using the specified language.

        :param language: The language with which the script is written in.
        :param script_name: The name of the :class:`coherence.aggregator.EntryAggregator` that needs to be evaluated.
        :param characteristics: Present only for serialization purposes.
        :param args: The arguments to be passed to the script for evaluation
        :return: an aggregator that is implemented in a script using the specified language.
        """
        return ScriptAggregator(language, script_name, characteristics, *args)

    @staticmethod
    def record(query_type: RecordType = RecordType.EXPLAIN) -> QueryRecorder:
        """Request a query plan using the session format and a server-side filter."""
        return QueryRecorder(query_type)

    @staticmethod
    def reduce(extractor_or_property: ExtractorExpression[T, E]) -> EntryAggregator[ReducerResult[K]]:
        """
        Return an aggregator that will return the extracted value for each entry in the map.

        :param extractor_or_property: the extractor or method/property name to provide values for aggregation
        :return: an aggregator that will return the extracted value for each entry in the map.
        """
        return ReducerAggregator(extractor_or_property)
