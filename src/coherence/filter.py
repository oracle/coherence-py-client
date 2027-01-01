# Copyright (c) 2022, 2026, Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

from __future__ import annotations

from abc import ABC
from dataclasses import dataclass
from enum import IntEnum
from typing import Any, Generic, Iterable, Set, TypeVar

from ._priority import Schedule, Timeout, _PriorityTask
from .extractor import ExtractorExpression, Extractors, ValueExtractor
from .pof import UnsupportedType
from .serialization import mappings, proxy

E = TypeVar("E")
K = TypeVar("K")
R = TypeVar("R")
T = TypeVar("T")
V = TypeVar("V")


class Filter(ABC):
    def __init__(self) -> None:
        """
        Constructs a new `Filter`.
        """
        super().__init__()

    def in_partitions(self, partition_count: int, ids: Iterable[int]) -> PartitionedFilter:
        """Query this predicate in the specified service partitions. An empty selection matches nothing."""
        return PartitionedFilter(self, partition_count, ids)

    def associated_with(self, key: K) -> KeyAssociatedFilter[K]:
        """Query this predicate only in the partition of the supplied anchor key."""
        return KeyAssociatedFilter(self, key)

    def And(self, other: Filter) -> Filter:
        """
        Return a composed filter that represents a short-circuiting logical `AND` of this filter and another.  When
        evaluating the composed filter, if this filter is `false`, then the *other* filter is not evaluated.

        Any exceptions thrown during evaluation of either filter are relayed to the caller; if evaluation of this
        filter throws an exception, the *other* filter will not be evaluated.

        :param other: a filter that will be logically-`AND` ed with this filter
        :return: a composed filter that represents the short-circuiting logical
         `AND` of this filter and the *other* filter
        """
        return AndFilter(self, other)

    def Or(self, other: Filter) -> Filter:
        """
        Return a composed predicate that represents a short-circuiting logical `OR` of this predicate and another.
        When evaluating the composed predicate, if this predicate is `true`, then the *other* predicate is not
        evaluated.

        Any exceptions thrown during evaluation of either predicate are relayed to the caller; if evaluation of this
        predicate throws an exception, the *other* predicate will not be evaluated.

        :param other: a predicate that will be logically-`OR` ed with this predicate
        :return: a composed predicate that represents the short-circuiting logical
         `OR` of this predicate and the *other* predicate
        """
        return OrFilter(self, other)

    def Xor(self, other: Filter) -> Filter:
        """
        Return a composed predicate that represents a logical `XOR` of this predicate and another.

        Any exceptions thrown during evaluation of either predicate are relayed to the caller; if evaluation of this
        predicate throws an exception, the *other* predicate will not be evaluated.

        :param other: a predicate that will be logically-`XOR` ed with this predicate
        :return: a composed predicate that represents the logical `XOR` of this predicate and the *other* predicate
        """
        return XorFilter(self, other)


class ExtractorFilter(Filter):
    def __init__(self, extractor: ExtractorExpression[T, E]):
        """
        Construct an `ExtractorFilter` for the given {@link extractor.ValueExtractor}.

        :param extractor: the {@link extractor.ValueExtractor} to use by this :class:`coherence.filter.Filter` or a
         method name to make a {@link UniversalExtractor} for; this parameter can also be a dot-delimited sequence of
         method names which would result in an ExtractorFilter based on the {@link ChainedExtractor} that is based on
         an array of corresponding ReflectionExtractor objects
        """
        super().__init__()
        if isinstance(extractor, ValueExtractor):
            self.extractor = extractor
        elif isinstance(extractor, str):
            self.extractor = Extractors.extract(extractor)
        else:
            raise ValueError("extractor cannot be any other type")


@proxy("filter.ComparisonFilter")
class ComparisonFilter(ExtractorFilter):
    def __init__(self, extractor: ExtractorExpression[T, E], value: V):
        """
        Construct a `ComparisonFilter`.

        :param extractor: the {@link extractor.ValueExtractor} to use by this :class:`coherence.filter.Filter` or the
         name of the method to invoke via reflection
        :param value: the object to compare the result with
        """
        super().__init__(extractor)
        self.value = value


@proxy("filter.EqualsFilter")
class EqualsFilter(ComparisonFilter):
    def __init__(self, extractor: ExtractorExpression[T, E], value: V):
        """
        Construct an EqualsFilter for testing equality.

        :param extractor: the {@link extractor.ValueExtractor} to use by this :class:`coherence.filter.Filter` or the
         name of the method to invoke via reflection
        :param value: the object to compare the result with
        """
        super().__init__(extractor, value)


@proxy("filter.NotEqualsFilter")
class NotEqualsFilter(ComparisonFilter):
    def __init__(self, extractor: ExtractorExpression[T, E], value: V):
        """
        Construct a `NotEqualsFilter` for testing inequality.

        :param extractor: the {@link extractor.ValueExtractor} to use by this :class:`coherence.filter.Filter` or the
         name of the method to invoke via reflection
        :param value: the object to compare the result with
        """
        super().__init__(extractor, value)


@proxy("filter.GreaterFilter")
class GreaterFilter(ComparisonFilter):
    def __init__(self, extractor: ExtractorExpression[T, E], value: V):
        """
        Construct a `GreaterFilter` for testing `Greater` condition.

        :param extractor: the :class:`coherence.extractor.ValueExtractor` to use
         by this :class:`coherence.filter.Filter` or the name of the method to
         invoke via reflection
        :param value: the object to compare the result with
        """
        super().__init__(extractor, value)


@proxy("filter.GreaterEqualsFilter")
class GreaterEqualsFilter(ComparisonFilter):
    def __init__(self, extractor: ExtractorExpression[T, E], value: V):
        """
        Construct a `GreaterEqualFilter` for testing `Greater or Equal` condition.

        :param extractor: the {@link extractor.ValueExtractor} to use by this :class:`coherence.filter.Filter` or the
         name of the method to invoke via reflection
        :param value: the object to compare the result with
        """
        super().__init__(extractor, value)


@proxy("filter.LessFilter")
class LessFilter(ComparisonFilter):
    def __init__(self, extractor: ExtractorExpression[T, E], value: V):
        """
        Construct a LessFilter for testing `Less` condition.

        :param extractor: the {@link extractor.ValueExtractor} to use by this :class:`coherence.filter.Filter` or the
         name of the method to invoke via reflection
        :param value: the object to compare the result with
        """
        super().__init__(extractor, value)


@proxy("filter.LessEqualsFilter")
class LessEqualsFilter(ComparisonFilter):
    def __init__(self, extractor: ExtractorExpression[T, E], value: V):
        """
        Construct a `LessEqualsFilter` for testing `Less or Equals` condition.

        :param extractor: the {@link extractor.ValueExtractor} to use by this :class:`coherence.filter.Filter` or the
         name of the method to invoke via reflection
        :param value: the object to compare the result with
        """
        super().__init__(extractor, value)


@proxy("filter.NotFilter")
class NotFilter(Filter):
    def __init__(self, filter: Filter):
        """
        Construct a `NotFilter` which negates the results of another filter.

        :param filter: The Filter whose results are negated by this filter.
        """
        super().__init__()
        self.filter = filter


@proxy("filter.IsNullFilter")
class IsNoneFilter(EqualsFilter):
    def __init__(self, extractor_or_method: ExtractorExpression[T, E]):
        """
        Construct a `IsNoneFilter` for testing equality to `None`.

        :param extractor_or_method: the {@link extractor.ValueExtractor} to use by this
         :class:`coherence.filter.Filter` or the name of the method to invoke via reflection
        """
        super().__init__(extractor_or_method, None)


@proxy("filter.IsNotNullFilter")
class IsNotNoneFilter(NotEqualsFilter):
    def __init__(self, extractor_or_method: ExtractorExpression[T, E]):
        """
        Construct a `IsNotNoneFilter` for testing inequality to `None`.

        :param extractor_or_method: the {@link extractor.ValueExtractor} to use by this
         :class:`coherence.filter.Filter` or the name of the method to invoke via reflection
        """
        super().__init__(extractor_or_method, None)


@proxy("filter.AlwaysFilter")
class AlwaysFilter(Filter):
    _instance: Any = None

    def __init__(self) -> None:
        """
        Construct a Filter which always evaluates to `true`.
        """
        super().__init__()


@proxy("filter.NeverFilter")
class NeverFilter(Filter):
    _instance: Any = None

    def __init__(self) -> None:
        """
        Construct a Filter which always evaluates to `false`.
        """
        super().__init__()


class ArrayFilter(Filter):
    def __init__(self, filters: list[Filter]):
        """
        Construct a logical filter that applies a binary operator to a filter array. The result is defined as:

          `filter[0] <op> filter[1] ... <op> filter[n]`

        :param filters: the filter array
        """
        super().__init__()
        self.filters = list(filters)


@proxy("filter.AllFilter")
class AllFilter(ArrayFilter):
    def __init__(self, filters: list[Filter]):
        """
        Construct an `all` filter. The result is defined as:

            `filter[0] && filter[1] ... && filter[n]`

        :param filters: an array of filters
        """
        super().__init__(filters)


@proxy("filter.AnyFilter")
class AnyFilter(ArrayFilter):
    def __init__(self, filters: list[Filter]):
        """
        Construct an `any` filter. The result is defined as:

            `filter[0] || filter[1] ... || filter[n]`

        :param filters: an array of filters
        """
        super().__init__(filters)


@proxy("filter.AndFilter")
class AndFilter(AllFilter):
    def __init__(self, left: Filter, right: Filter):
        """
        Construct an `AND` filter. The result is defined as:

              `filterLeft && filterRight`

        :param left: the "left" filter
        :param right: the "right" filter
        """
        super().__init__([left, right])


@proxy("filter.OrFilter")
class OrFilter(AnyFilter):
    def __init__(self, left: Filter, right: Filter):
        """
        Construct an `OR` filter. The result is defined as:

              `filterLeft || filterRight`

        :param left: the "left" filter
        :param right: the "right" filter
        """
        super().__init__([left, right])


@proxy("filter.XorFilter")
class XorFilter(ArrayFilter):
    def __init__(self, left: Filter, right: Filter):
        """
        Construct an `XOR` filter. The result is defined as:

              `filterLeft ^ filterRight`

        :param left: the "left" filter
        :param right: the "right" filter
        """
        super().__init__([left, right])


@proxy("filter.BetweenFilter")
class BetweenFilter(AndFilter):
    def __init__(
        self,
        extractor_or_method: ExtractorExpression[T, E],
        from_range: Any,
        to_range: Any,
        include_lower_bound: bool = True,
        include_upper_bound: bool = True,
    ):
        """
        Filter which compares the result of a method invocation with a value for "Between" condition.  We use the
        standard ISO/IEC 9075:1992 semantic, according to which "X between Y and Z" is equivalent to "X >= Y && X <=
        Z". In a case when either result of a method invocation or a value to compare are equal to None,
        then evaluate test yields `false`. This approach is equivalent to the way the NULL values are handled by SQL.

        Construct a `BetweenFilter` for testing "Between" condition.

        :param extractor_or_method: the {@link extractor.ValueExtractor} to use by this
         :class:`coherence.filter.Filter` or the name of the method to invoke via reflection
        :param from_range: the lower bound of the range
        :param to_range: the upper bound of the range
        :param include_lower_bound: a flag indicating whether values matching the lower bound evaluate to true
        :param include_upper_bound: a flag indicating whether values matching the upper bound evaluate to true
        """
        left = (
            GreaterEqualsFilter(extractor_or_method, from_range)
            if include_lower_bound
            else GreaterFilter(extractor_or_method, from_range)
        )
        right = (
            LessEqualsFilter(extractor_or_method, to_range)
            if include_upper_bound
            else LessFilter(extractor_or_method, to_range)
        )
        super().__init__(left, right)


@proxy("filter.ContainsFilter")
class ContainsFilter(ComparisonFilter):
    def __init__(self, extractor_or_method: ExtractorExpression[T, E], value: V):
        """
        Filter which tests a collection or array value returned from a method invocation for containment of a given
        value.

        Construct a `ContainsFilter` for testing containment of the given object.

        :param extractor_or_method: the {@link extractor.ValueExtractor} to use by this
         :class:`coherence.filter.Filter` or the name of the method to invoke via reflection
        :param value: the object that a collection or array is tested to contain
        """
        super().__init__(extractor_or_method, value)


@proxy("filter.ContainsAnyFilter")
class ContainsAnyFilter(ComparisonFilter):
    def __init__(self, extractor_or_method: ExtractorExpression[T, E], values: Set[Any]):
        """
        Filter which tests Collection or Object array value returned from a method invocation for containment of any
        value in a Set.

        Construct a `ContainsAnyFilter` for testing containment of any value within the given Set.

        :param extractor_or_method: the {@link extractor.ValueExtractor} to use by this
         :class:`coherence.filter.Filter` or the name of the method to invoke via reflection
        :param values: the Set of values that a Collection or array is tested to contain
        """
        super().__init__(extractor_or_method, values)


@proxy("filter.ContainsAllFilter")
class ContainsAllFilter(ComparisonFilter):
    def __init__(self, extractor_or_method: ExtractorExpression[T, E], values: Set[Any]):
        """
        Filter which tests a Collection or array value returned from a method invocation for containment of all
        values in a Set.

        Construct an `ContainsAllFilter` for testing containment of the given Set of values.

        :param extractor_or_method: the {@link extractor.ValueExtractor} to use by this
         :class:`coherence.filter.Filter` or the name of the method to invoke via reflection
        :param values: the Set of values that a Collection or array is tested to contain
        """
        super().__init__(extractor_or_method, values)


@proxy("util.filter.LimitFilter")
class _PageFilter(Filter):
    """Fresh server offset query. No cross-request anchors."""

    def __init__(self, predicate: Filter, size: int, number: int, order: object):
        self.filter = predicate
        self.pageSize = size
        self.page = number
        self.comparator = order


def _validate_partition_predicate(predicate: Filter, ancestors: tuple[int, ...] = ()) -> None:
    if id(predicate) in ancestors or not isinstance(predicate, Filter):
        raise ValueError("Expected a backing query predicate")
    if isinstance(
        predicate,
        (
            KeyAssociatedFilter,
            PartitionedFilter,
            InKeySetFilter,
            _PageFilter,
            MapEventFilter,
            ValueChangeEventFilter,
            _EventProjection,
        ),
    ):
        raise ValueError("Cannot nest event or query-only restrictions in a partition query")
    if isinstance(predicate, (NotFilter, PriorityFilter)):
        _validate_partition_predicate(predicate.filter, ancestors + (id(predicate),))
    elif isinstance(predicate, ArrayFilter):
        for part in predicate.filters:
            _validate_partition_predicate(part, ancestors + (id(predicate),))


@proxy("net.partition.PartitionSet")
@dataclass(frozen=True)
class _PartitionSet:
    count: int
    ids: tuple[int, ...]

    @property
    def words(self) -> tuple[int, ...]:
        # Java numbers bits from the low end of each signed long.
        bits = [0] * ((self.count + 63) // 64)
        for index in self.ids:
            word, bit = divmod(index, 64)
            bits[word] |= 1 << bit
        return tuple(x - (1 << 64) if x >= (1 << 63) else x for x in bits)

    def __deepcopy__(self, memo: dict[int, object]) -> _PartitionSet:
        # The JSON fields below are a wire representation of immutable state.
        return self

    def __getstate__(self) -> dict[str, Any]:
        tail = self.count % 64
        return {
            "bits": list(self.words),
            "markedCount": len(self.ids),
            "partitionCount": self.count,
            "tailMask": (1 << tail) - 1 if tail else -1,
        }


@proxy("util.filter.PartitionedFilter")
class PartitionedFilter(Filter):
    """Query a set of service partitions by zero-based ID. Supply the service's actual partition count."""

    def __init__(self, filter: Filter, partition_count: int, ids: Iterable[int]) -> None:
        super().__init__()
        if type(partition_count) is not int or not 1 <= partition_count <= 65535:
            raise ValueError("Expected a service partition count in [1, 65535]")
        seen: set[int] = set()
        for index in ids:
            if type(index) is not int or not 0 <= index < partition_count:
                raise ValueError("Partition ID outside the service partition range")
            if index in seen:
                raise ValueError("Duplicate partition ID")
            seen.add(index)
        self.filter = filter
        self.partitions = _PartitionSet(partition_count, tuple(sorted(seen)))
        self._validate()

    def _validate(self) -> None:
        if type(self.partitions) is not _PartitionSet:
            raise ValueError("Invalid partition set")
        _validate_partition_predicate(self.filter)


@proxy("filter.KeyAssociatedFilter")
@mappings({"host_key": "hostKey"})
class KeyAssociatedFilter(Filter, Generic[K]):
    """Restrict a backing query to the partition of an anchor, even if the anchor is absent."""

    def __init__(self, filter: Filter, key: K) -> None:
        super().__init__()
        self.filter = filter
        self.host_key = key
        self._validate()

    def _validate(self) -> None:
        _validate_partition_predicate(self.filter)
        if self.host_key is None or isinstance(self.host_key, Filter):
            raise ValueError("KeyAssociatedFilter requires an anchor key")
        try:
            hash(self.host_key)
        except TypeError as error:
            raise ValueError("KeyAssociatedFilter requires a hashable anchor key") from error


@proxy("filter.InKeySetFilter")
class InKeySetFilter(Filter, Generic[K]):
    """Restrict a query to a snapshot of the supplied keys. Not a listener predicate."""

    def __init__(self, filter: Filter, keys: Iterable[K]) -> None:
        super().__init__()
        self.filter = filter
        self.keys = list(keys)


@dataclass(frozen=True, slots=True)
class _ViewKeys(Filter):
    """The private aggregate selector and the corresponding expected reducer keys."""

    predicate: Filter
    frames: tuple[bytes, ...]


@proxy("filter.InFilter")
class InFilter(ComparisonFilter):
    def __init__(self, extractor_or_method: ExtractorExpression[T, E], values: Set[Any]):
        """
        Filter which checks whether the result of a method invocation belongs to a predefined set of values.

        Construct an `InFilter` for testing `In` condition.

        :param extractor_or_method: the {@link extractor.ValueExtractor} to use by this
         :class:`coherence.filter.Filter` or the name of the method to invoke via reflection
        :param values: the Set of values that a Collection or array is tested to contain
        """
        super().__init__(extractor_or_method, values)


@proxy("filter.LikeFilter")
class LikeFilter(ComparisonFilter):
    # Java uses NUL for no escape. Leave the default out of the JSON properties.
    escapeChar: str = "\0"

    @staticmethod
    def _validate_escape(escape: str) -> None:
        if type(escape) is not str or len(escape) != 1 or ord(escape) > 0xFFFF or 0xD800 <= ord(escape) <= 0xDFFF:
            raise UnsupportedType("LikeFilter escape must be one non-surrogate Java char")

    def __init__(
        self,
        extractor_or_method: ExtractorExpression[T, E],
        pattern: str,
        escape_char: str = "\0",
        ignore_case: bool = False,
    ):
        """
        Filter which compares the result of a method invocation with a value for pattern match. A pattern can include
        regular characters and wildcard characters `_` and `%`.

        During pattern matching, regular characters must exactly match the characters in an evaluated string.
        Wildcard character `_` (underscore) can be matched with any single character, and wildcard character `%` can
        be matched with any string fragment of zero or more characters.

        Construct a `LikeFilter` for pattern match.

        :param extractor_or_method: the :class:`coherence.extractor.ValueExtractor` to use by this
         :class:`coherence.filter.Filter` or the name of the method to invoke via reflection
        :param pattern: the string pattern to compare the result with
        :param escape_char: one Java character for escaping `%` and `_`. Defaults to no escape.
        :param ignore_case: `true` to be case-insensitive
        """
        super().__init__(extractor_or_method, pattern)
        self._validate_escape(escape_char)
        if escape_char != "\0":
            self.escapeChar = escape_char
        self.ignoreCase = ignore_case


@proxy("filter.RegexFilter")
class RegexFilter(ComparisonFilter):
    def __init__(self, extractor_or_method: ExtractorExpression[T, E], regex: str):
        """
        Filter which uses the regular expression pattern match defined by the Java's `String.matches` contract. This
        implementation is not index aware and will not take advantage of existing indexes.

        :param extractor_or_method: the {@link extractor.ValueExtractor} to use by this
         :class:`coherence.filter.Filter` or the name of the method to invoke via reflection
        :param regex: the regular expression to match the result with
        """
        super().__init__(extractor_or_method, regex)


@proxy("filter.PredicateFilter")
class PredicateFilter(ExtractorFilter):
    def __init__(self, extractor_or_method: ExtractorExpression[T, E], predicate: Any):
        """
        A predicate based :class:`coherence.filter.ExtractorFilter`

        Constructs a :class:`coherence.filter.PredicateFilter`

        :param extractor_or_method: the {@link extractor.ValueExtractor} to use by this
         :class:`coherence.filter.Filter` or the name of the method to invoke via reflection
        :param predicate: predicate for testing the value. The object must have an '@class' attribute.
        """
        super().__init__(extractor_or_method)
        self.predicate = predicate


@proxy("filter.PresentFilter")
class PresentFilter(Filter):
    _instance: Any = None

    def __init__(self) -> None:
        """
        Filter which returns true for entries that currently exist in a map.

        This Filter is intended to be used solely in combination with a
        :class:`coherence.processor.ConditionalProcessor` and is unnecessary for standard
        :class:`coherence.client.NamedMap` operations.
        """
        super().__init__()
        if PresentFilter._instance is None:
            PresentFilter._instance = self


@proxy("filter.MapEventFilter")
class MapEventFilter(Filter, Generic[K, V]):
    INSERTED = 0x0001
    """This value indicates that insert events should be evaluated.
       The event will be fired if there is no filter specified or the
       filter evaluates to true for a new value."""

    UPDATED: int = 0x0002
    """This value indicates that update events should be evaluated.
       The event will be fired if there is no filter specified or the
       filter evaluates to true when applied to either old or new value."""

    DELETED: int = 0x0004
    """This value indicates that delete events should be evaluated.
       The event will be fired if there is no filter specified or the
       filter evaluates to true for an old value."""

    UPDATED_ENTERED: int = 0x0008
    """This value indicates that update events should be evaluated, but only if filter
        evaluation is `false` for the old value and true for the new value. This corresponds to an item
        that was not in a keySet filter result changing such that it would now
        be in that keySet filter result."""

    UPDATED_LEFT: int = 0x0010
    """This value indicates that update events should be evaluated, but only if filter
       evaluation is `true` for the old value and false for the new value. This corresponds to an item
       that was in a keySet filter result changing such that it would no
       longer be in that keySet filter result."""

    UPDATED_WITHIN: int = 0x0020
    """This value indicates that update events should be evaluated, but only if filter
       evaluation is true for both the old and the new value. This corresponds to an item
       that was in a keySet filter result changing but not leaving the keySet
       filter result."""

    ALL: int = INSERTED | UPDATED | DELETED
    """This value indicates that all events should be evaluated."""

    KEY_SET: int = INSERTED | DELETED | UPDATED_ENTERED | UPDATED_LEFT
    """This value indicates that all events that would affect the result of
       a NamedMap.keySet(Filter) query should be evaluated."""

    def __init__(self, mask: int, filter: Filter | None = None) -> None:
        """
        Filter which evaluates the content of a MapEvent object according to the specified criteria.  This filter is
        intended to be used by various map listeners that are interested in particular subsets of MapEvent
        notifications emitted by the map.

        Construct a MapEventFilter that evaluates MapEvent objects based on the specified combination of event types.

        :param mask: combination of any E_* values or the filter passed previously to a keySet() query method
        :param filter: the filter used for evaluating event values
        """
        super().__init__()
        if type(mask) is not int or not 0 < mask <= 0x3F:
            raise ValueError("Invalid event mask")
        self.mask: int = mask
        self.filter = filter

    @classmethod
    def from_mask(cls, mask: int) -> MapEventFilter[K, V]:
        """TODO DOCS"""

        return cls(mask, AlwaysFilter())

    @classmethod
    def from_filter(cls, filter: Filter) -> MapEventFilter[K, V]:
        """TODO DOCS"""

        return cls(cls.ALL, filter)


class EventOrigin(IntEnum):
    """Origin mask for CacheEventFilter. A synthetic event can represent expiry or eviction."""

    SYNTHETIC = 1
    NATURAL = 2
    BOTH = 3


@proxy("util.filter.ValueChangeEventFilter")
class ValueChangeEventFilter(Filter):
    """Select updates where the extracted values differ."""

    def __init__(self, extractor: ExtractorExpression[Any, Any]):
        from ._repair import _validate_value_extractor

        self.extractor = Extractors.extract(extractor) if isinstance(extractor, str) else extractor
        _validate_value_extractor(self.extractor, projection=True)


class _MaskedEventFilter(MapEventFilter[Any, Any]):
    def __init__(self, mask: int, predicate: Filter | None):
        from ._repair import _validate_predicate

        if type(mask) is not int or not 0 < mask <= 0x3F:
            raise ValueError("Invalid event mask")
        predicate = AlwaysFilter() if predicate is None else predicate
        _validate_predicate(predicate)
        super().__init__(mask, predicate)


@proxy("util.filter.CacheEventFilter")
class CacheEventFilter(_MaskedEventFilter):
    """Select events by kind, source predicate and natural or synthetic origin."""

    def __init__(self, mask: int, filter: Filter | None = None, origin: EventOrigin = EventOrigin.BOTH):
        super().__init__(mask, filter)
        if not isinstance(origin, EventOrigin):
            raise TypeError("Expected an EventOrigin")
        self.syntheticMask = origin.value


class SemiLiteEventFilter(_MaskedEventFilter):
    """POF-only event transformation retaining the new value and omitting the old value."""


@proxy("util.filter.PriorityFilter")
class PriorityFilter(Filter, _PriorityTask):
    """Wrap a query predicate in server-side scheduling and timeout settings."""

    def __init__(
        self,
        filter: Filter,
        execution_timeout: int = Timeout.DEFAULT,
        request_timeout: int = Timeout.DEFAULT,
        scheduling_priority: Schedule = Schedule.STANDARD,
    ):
        from ._repair import _validate_predicate

        _validate_predicate(filter)
        _PriorityTask.__init__(self, execution_timeout, request_timeout, scheduling_priority)
        self.filter = filter


_EVENT_SELECTORS = (ValueChangeEventFilter, CacheEventFilter, SemiLiteEventFilter)


@proxy("util.transformer.ExtractorEventTransformer")
class _ExtractorEventTransformer:
    def __init__(self, extractor: ValueExtractor[Any, Any]) -> None:
        self.extractorNew = extractor
        self.extractorOld = extractor


@proxy("util.filter.MapEventTransformerFilter")
class _EventProjection(Filter):
    def __init__(self, predicate: Filter, extractor: ValueExtractor[Any, Any], mask: int = MapEventFilter.ALL) -> None:
        self.filter: MapEventFilter[Any, Any] = MapEventFilter(mask, predicate)
        self.transformer = _ExtractorEventTransformer(extractor)


@dataclass(frozen=True, slots=True)
class _EncodedEventFilter:
    """Listener-only selector. Sharing, restoration and removal use the original bytes."""

    data: bytes
    transformed: bool = True


class Filters:
    @staticmethod
    def in_partitions(filter: Filter, partition_count: int, ids: Iterable[int]) -> PartitionedFilter:
        """Snapshot partition IDs for an outermost keys, entries or values query."""
        return PartitionedFilter(filter, partition_count, ids)

    @staticmethod
    def associated_with(filter: Filter, key: K) -> KeyAssociatedFilter[K]:
        """Use as the outermost filter of an entries, keys or values query."""
        return KeyAssociatedFilter(filter, key)

    @staticmethod
    def for_keys(filter: Filter, keys: Iterable[K]) -> InKeySetFilter[K]:
        """Return a query-only restriction for entries, keys and values."""
        return InKeySetFilter(filter, keys)

    @staticmethod
    def all(filters: list[Filter]) -> Filter:
        """
        Return a composite filter representing logical `AND` of all specified filters.

        :param filters: a variable number of filters
        :return: a composite filter representing logical `AND` of all specified filters
        """
        return AllFilter(filters)

    @staticmethod
    def always() -> Filter:
        """
        Return a filter that always evaluates to true.

        :return: a filter that always evaluates to true.
        """
        return AlwaysFilter()

    @staticmethod
    def any(filters: list[Filter]) -> Filter:
        """
        Return a composite filter representing logical OR of all specified filters.

        :param filters: a variable number of filters
        :return: a composite filter representing logical `OR` of all specified filters
        """
        return AnyFilter(filters)

    @staticmethod
    def array_contains(extractor_or_method: ExtractorExpression[T, E], value: V) -> Filter:
        """
        Return a filter that tests if the extracted array contains the specified value.

        :param extractor_or_method: the :class:`extractor.ValueExtractor` used by this filter or the name of the
               method to invoke via reflection
        :param value: the object that a Collection or Object array is tested to contain
        :return: a filter that tests if the extracted array contains the specified value
        """
        return ContainsFilter(extractor_or_method, value)

    @staticmethod
    def array_contains_all(extractor_or_method: ExtractorExpression[T, E], values: Set[Any]) -> Filter:
        """
        Return a filter that tests if the extracted array contains `all` of the specified values.

        :param extractor_or_method: the :class:`extractor.ValueExtractor` used by this filter or the name of the
               method to invoke via reflection
        :param values: the set of objects that a Collection or Object array is tested to contain
        :return: a filter that tests if the extracted array contains `all` of the specified values
        """
        return ContainsAllFilter(extractor_or_method, values)

    @staticmethod
    def array_contains_any(extractor_or_method: ExtractorExpression[T, E], values: Set[Any]) -> Filter:
        """
        Return a filter that tests if the extracted array contains `any` of the specified values.

        :param extractor_or_method: the :class:`extractor.ValueExtractor` used by this filter or the name of the
               method to invoke via reflection
        :param values: the set of objects that a Collection or Object array is tested to contain
        :return: a filter that tests if the extracted array contains `any` of the specified values
        """
        return ContainsAnyFilter(extractor_or_method, values)

    @staticmethod
    def between(
        extractor_or_method: ExtractorExpression[T, E],
        from_range: Any,
        to_range: Any,
        include_lower_bound: bool = True,
        include_upper_bound: bool = True,
    ) -> Filter:
        """
        Return a filter that includes both bounds by default.
        Pass ``False`` for either bound to exclude that endpoint.

        :param extractor_or_method: the {@link extractor.ValueExtractor} used by this filter or the name of the
         method to invoke via reflection
        :param from_range: the lower bound to compare the extracted value with
        :param to_range:   the upper bound to compare the extracted value with
        :param include_lower_bound: a flag indicating whether values matching the lower bound evaluate to `true`
        :param include_upper_bound: a flag indicating whether values matching the upper bound evaluate to `true`
        :return: a filter that tests if the extracted value is between the specified values
        """
        return BetweenFilter(extractor_or_method, from_range, to_range, include_lower_bound, include_upper_bound)

    @staticmethod
    def contains(extractor_or_method: ExtractorExpression[T, E], value: V) -> Filter:
        """
        Return a filter that tests if the extracted collection contains the specified value.

        :param extractor_or_method: the :class:`extractor.ValueExtractor` used by this filter or the name of the
               method to invoke via reflection
        :param value: the object that a Collection or Object array is tested to contain
        :return: a filter that tests if the extracted collection contains the specified value
        """
        return ContainsFilter(extractor_or_method, value)

    @staticmethod
    def contains_all(extractor_or_method: ExtractorExpression[T, E], values: Set[Any]) -> Filter:
        """
        Return a filter that tests if the extracted collection contains `all` of the specified values.

        :param extractor_or_method: the :class:`extractor.ValueExtractor` used by this filter or the name of the
               method to invoke via reflection
        :param values: the set of objects that a Collection or Object array is tested to contain
        :return: a filter that tests if the extracted collection contains `all` of the specified values
        """
        return ContainsAllFilter(extractor_or_method, values)

    @staticmethod
    def contains_any(extractor_or_method: ExtractorExpression[T, E], values: Set[Any]) -> Filter:
        """
        Return a filter that tests if the extracted collection contains `any` of the specified values.

        :param extractor_or_method: the :class:`extractor.ValueExtractor` used by this filter or the name of the
               method to invoke via reflection
        :param values: the set of objects that a Collection or Object array is tested to contain
        :return: a filter that tests if the extracted collection contains `any` of the specified values
        """
        return ContainsAnyFilter(extractor_or_method, values)

    @staticmethod
    def equals(extractor_or_method: ExtractorExpression[T, E], value: Any) -> Filter:
        """
        Return a filter that tests for equality against the extracted value.

        :param extractor_or_method: the :class:`extractor.ValueExtractor` used by this filter or the name of the
               method to invoke via reflection
        :param value: the value to compare the extracted value with
        :return: a filter that tests for equality
        """
        return EqualsFilter(extractor_or_method, value)

    @staticmethod
    def value_change(extractor: ExtractorExpression[Any, Any]) -> ValueChangeEventFilter:
        """Listen for updates that change the extracted property or method result."""
        return ValueChangeEventFilter(extractor)

    @staticmethod
    def cache_event(
        mask: int = MapEventFilter.ALL, filter: Filter | None = None, origin: EventOrigin = EventOrigin.BOTH
    ) -> CacheEventFilter:
        """Select events by mask, value predicate and origin."""
        return CacheEventFilter(mask, filter, origin)

    @staticmethod
    def semi_lite(mask: int = MapEventFilter.ALL, filter: Filter | None = None) -> SemiLiteEventFilter:
        """Request only the new value in a full POF filter listener."""
        return SemiLiteEventFilter(mask, filter)

    @staticmethod
    def priority(
        filter: Filter,
        execution_timeout: int = Timeout.DEFAULT,
        request_timeout: int = Timeout.DEFAULT,
        scheduling_priority: Schedule = Schedule.STANDARD,
    ) -> PriorityFilter:
        """Set the server priority and timeouts in milliseconds for a query."""
        return PriorityFilter(filter, execution_timeout, request_timeout, scheduling_priority)

    @staticmethod
    def event(filter: Filter, mask: int = MapEventFilter.KEY_SET) -> Filter:
        """
        Returns a filter that may be passed to a :class:`event.MapListener` to restrict the events sent
        to the listener to a subset of the notifications emitted by the map.

        :param filter: the filter used to evaluate event values
        :param mask: the event mask
        :return: a filter that may be passed to a :class:`event.MapListener` to restrict the events sent
                 to the listener to a subset of the notifications emitted by the map
        """

        return MapEventFilter(mask, filter)

    @staticmethod
    def greater(extractor_or_method: ExtractorExpression[T, E], value: Any) -> Filter:
        """
        Returns instance of :class:`coherence.filter.GreaterFilter` to test
        `Greater` condition

        :param extractor_or_method: the :class:`coherence.extractor.ValueExtractor` to use
         by this :class:`coherence.filter.Filter` or the name of the method to
         invoke via reflection
        :param value: the object to compare the result with
        :return: an instance of :class:`coherence.filter.GreaterFilter`
        """
        return GreaterFilter(extractor_or_method, value)

    @staticmethod
    def greater_equals(extractor_or_method: ExtractorExpression[T, E], value: Any) -> Filter:
        """
        Returns instance of :class:`coherence.filter.GreaterEqualsFilter` to
        test `Greater or Equal` condition

        :param extractor_or_method: the :class:`coherence.extractor.ValueExtractor` to use
         by this :class:`coherence.filter.Filter` or the name of the method to
         invoke via reflection
        :param value: the object to compare the result with
        :return: an instance of :class:`coherence.filter.GreaterEqualsFilter`
        """
        return GreaterEqualsFilter(extractor_or_method, value)

    @staticmethod
    def is_in(extractor_or_method: ExtractorExpression[T, E], values: Set[Any]) -> Filter:
        """
        Returns instance of :class:`coherence.filter.InFilter` to check whether
         the result of a method invocation belongs to a predefined set of values.

        :param extractor_or_method: the :class:`coherence.extractor.ValueExtractor` to use
         by this :class:`coherence.filter.Filter` or the name of the method to
         invoke via reflection
        :param values: the Set of values that a Collection or array is tested to contain
        :return: an instance of :class:`coherence.filter.InFilter`
        """
        return InFilter(extractor_or_method, values)

    @staticmethod
    def is_not_none(extractor_or_method: ExtractorExpression[T, E]) -> Filter:
        """
        Returns instance of :class:`coherence.filter.IsNotNoneFilter` for
        testing inequality to `None`.

        :param extractor_or_method: the :class:`coherence.extractor.ValueExtractor` to use
         by this :class:`coherence.filter.Filter` or the name of the method to
         invoke via reflection
        :return: an instance of :class:`coherence.filter.IsNotNoneFilter`
        """
        return IsNotNoneFilter(extractor_or_method)

    @staticmethod
    def is_none(extractor_or_method: ExtractorExpression[T, E]) -> Filter:
        """
        Returns instance of :class:`coherence.filter.IsNoneFilter` for
        testing equality to `None`.

        :param extractor_or_method: the :class:`coherence.extractor.ValueExtractor` to use
         by this :class:`coherence.filter.Filter` or the name of the method to
         invoke via reflection
        :return: an instance of :class:`coherence.filter.IsNoneFilter`
        """
        return IsNoneFilter(extractor_or_method)

    @staticmethod
    def less(extractor_or_method: ExtractorExpression[T, E], value: Any) -> Filter:
        """
        Returns instance of :class:`coherence.filter.LessFilter` for testing
        `Less` condition.

        :param extractor_or_method: the :class:`coherence.extractor.ValueExtractor` to use
         by this :class:`coherence.filter.Filter` or the name of the method to
         invoke via reflection
        :param value: the object to compare the result with
        :return: an instance of :class:`coherence.filter.LessFilter`
        """
        return LessFilter(extractor_or_method, value)

    @staticmethod
    def less_equals(extractor_or_method: ExtractorExpression[T, E], value: Any) -> Filter:
        """
        Returns instance of :class:`coherence.filter.LessEqualsFilter` for testing
        `Less or Equals` condition.

        :param extractor_or_method: the :class:`coherence.extractor.ValueExtractor` to use
         by this :class:`coherence.filter.Filter` or the name of the method to
         invoke via reflection
        :param value: the object to compare the result with
        :return: an instance of :class:`coherence.filter.LessEqualsFilter`
        """
        return LessEqualsFilter(extractor_or_method, value)

    @staticmethod
    def like(
        extractor_or_method: ExtractorExpression[T, E], pattern: str, escape: str = "\0", ignore_case: bool = False
    ) -> Filter:
        """
        Returns instance of :class:`coherence.filter.LikeFilter` for pattern matching.

        :param extractor_or_method: the :class:`coherence.extractor.ValueExtractor` to use by this
         :class:`coherence.filter.Filter` or the name of the method to invoke via reflection
        :param pattern: the string pattern to compare the result with
        :param escape: one Java character for escaping `%` and `_`. Defaults to no escape.
        :param ignore_case: `true` to be case-insensitive
        :return: an instance of :class:`coherence.filter.LikeFilter`
        """
        return LikeFilter(extractor_or_method, pattern, escape, ignore_case)

    @staticmethod
    def negate(filter: Filter) -> Filter:
        """
        Returns instance of :class:`coherence.filter.NotFilter` which negates
         the results of another filter.

        :param filter: The Filter whose results are negated by this filter.
        :return: an instance of :class:`coherence.filter.NotFilter`
        """
        return NotFilter(filter)

    @staticmethod
    def never() -> Filter:
        """
        Returns instance of :class:`coherence.filter.NeverFilter` which always
        evaluates to `false`.

        :return: an instance of :class:`coherence.filter.NeverFilter`
        """
        return NeverFilter()

    @staticmethod
    def not_equals(extractor_or_method: ExtractorExpression[T, E], value: Any) -> Filter:
        """
        Returns instance of :class:`coherence.filter.NotEqualsFilter` for testing
         inequality.

        :param extractor_or_method: the :class:`coherence.extractor.ValueExtractor` to use
         by this :class:`coherence.filter.Filter` or the name of the method to
         invoke via reflection
        :param value: the object to compare the result with
        :return: an instance of :class:`coherence.filter.NotEqualsFilter`
        """
        return NotEqualsFilter(extractor_or_method, value)

    @staticmethod
    def present() -> Filter:
        """
        Returns instance of :class:`coherence.filter.PresentFilter` which
         returns true for entries that currently exist in a map.

        :return: an instance of :class:`coherence.filter.PresentFilter`
        """
        return PresentFilter()

    @staticmethod
    def regex(extractor_or_method: ExtractorExpression[T, E], regex: str) -> Filter:
        """
        Returns instance of :class:`coherence.filter.RegexFilter` which uses
         the regular expression pattern match defined by the Java's
         `String.matches` contract.

        :param extractor_or_method: the :class:`coherence.extractor.ValueExtractor` to use
         by this :class:`coherence.filter.Filter` or the name of the method to
         invoke via reflection
        :param regex: the regular expression to match the result with
        :return: an instance of :class:`coherence.filter.RegexFilter`
        """
        return RegexFilter(extractor_or_method, regex)
