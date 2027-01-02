# Copyright (c) 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Numbered LimitFilter queries on a pass-through Extend POF proxy."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, Callable, TypeVar

from . import _extend
from . import _extend_operations as op
from . import _extend_wire as wire
from . import _pof as pof
from ._local_query import local_order
from .client import OperationNotSupportedError
from .comparator import Comparator, InverseComparator, SafeComparator
from .extractor import Extractors
from .filter import Filter
from .query import QueryPager
from .serialization import PofSerializer

if TYPE_CHECKING:
    from ._extend_client import _ExtendCache

T = TypeVar("T")
_NULL = op.ints(pof._NULL)


def _integer(reader: wire.Response) -> int:
    tag = reader.packed()
    if tag == pof._INT32:
        return reader.packed()
    if pof._TWENTY_TWO <= tag <= pof._MINUS_ONE:
        return pof._ZERO - tag
    raise wire.ProtocolError("Expected a LimitFilter integer")


def _cookie(reader: wire.Response) -> bytes | None:
    # BinaryMap.limitQuerySequential sends the remaining member IDs, skip
    # within the first member and global skip. Never forward arbitrary POF.
    start = reader.pos
    if len(reader.data) - start > op._MAX_COOKIE + 1:
        raise wire.ProtocolError("Oversized LimitFilter cookie")
    tag = reader.packed()
    if tag == pof._NULL:
        return None
    if tag != pof._ARRAY:
        raise wire.ProtocolError("Expected a LimitFilter cookie array")
    reader.expect(3)
    members = reader.packed()
    if members == pof._NULL:
        if (_integer(reader), _integer(reader)) != (-1, -1):
            raise wire.ProtocolError("Invalid terminal LimitFilter cookie")
    else:
        if members != pof._ARRAY:
            raise wire.ProtocolError("Invalid LimitFilter members")
        count = reader.count()
        ids = {_integer(reader) for _ in range(count)}
        local, total = _integer(reader), _integer(reader)
        if not ids or len(ids) != count or min(ids) <= 0 or not 0 <= local <= total:
            raise wire.ProtocolError("Invalid LimitFilter cookie")
    return reader.data[start : reader.pos]


class _Limit(op.Traversal):
    """Use Query 41's row validation, with exactly one reply and a different tail."""

    def __init__(
        self,
        codec: PofSerializer,
        predicate: bytes,
        size: int,
        number: int,
        order: bytes,
        keys_only: bool,
        cookie: bytes | None,
    ):
        self._size, self._number, self._order = size, number, order
        self._filter_type = pof._Reader(predicate, framed=False).packed()
        fields = op.ints(1, 78, 0, 0) + predicate + op.ints(1, pof._INT32, size)
        if number:
            fields += op.ints(2, pof._INT32, number)
        fields += op.ints(3) + order + op.ints(4, pof._NULL, 5, pof._NULL, -1)
        super().__init__(codec, op.QUERY, fields, None, keys_only=keys_only)
        # Property 3 is exclusively for ordinary Binary transfer cookies.
        self._fields += op.ints(4) + (cookie or _NULL)

    def _continuation(self, response: wire.Response) -> bytes | None:
        response.expect(7, 78, 0, 0)
        # Java can normalize the inner control. Never execute or adopt the
        # returned predicate. Future calls always use the original bytes.
        inner = response.read()
        if not isinstance(inner, pof.UserType) or inner.type_id != self._filter_type or inner.version != 0:
            raise wire.ProtocolError("Unexpected LimitFilter predicate")
        response.expect(1)
        size = _integer(response)
        field = response.packed()
        number = 0
        if field == 2:
            number = _integer(response)
            field = response.packed()
        if field != 3 or (size, number) != (self._size, self._number):
            raise wire.ProtocolError("Mismatched LimitFilter page")
        if response.take(len(self._order)) != self._order:
            raise wire.ProtocolError("Mismatched LimitFilter comparator")
        # ViewMap pass-through leaves both value anchors null. An adapting
        # proxy may already have sliced on anchors. Never slice that again.
        response.expect(4, pof._NULL, 5, pof._NULL, -1, 8)
        if self._order != _NULL:
            response.expect(pof._NULL)
            return None
        if self._rows > size:
            raise wire.ProtocolError("Server exceeded page size")
        return _cookie(response)


class ExtendPager(QueryPager[T]):
    def __init__(
        self,
        cache: _ExtendCache[Any, Any],
        size: int,
        predicate: Filter | None,
        order: Comparator | None,
        decode: Callable[[bytes, bytes], T],
        *,
        keys_only: bool = False,
    ):
        cache._check_active()
        self._configure(size, predicate, order)
        if size > op._MAX_ROWS:
            raise ValueError("Extend page size exceeds row limit")
        self._cache = cache
        self._decode = decode
        self._keys_only = keys_only
        self._channel: _extend.Cache | None = None
        self._epoch = cache._query_epoch
        self._cookie: bytes | None = None
        self._comparator = _NULL
        codec = cache._owner._codec
        if self._order is not None:
            # A nulls-last SafeComparator can still produce a nulls-first
            # candidate prefix. Local sorting cannot recover omitted values.
            if not (
                type(self._order) is SafeComparator
                and self._order.nullFirst is True
                and self._order.comparator is None
                or type(self._order) is InverseComparator
                and self._order.comparator is None
            ):
                raise OperationNotSupportedError("Extend pages require SafeComparator() or InverseComparator()")
            self._comparator = op.inline(codec._serialize_comparator(self._order))
        self._selection = op.inline(codec._serialize_predicate(self._predicate))

    async def aclose(self) -> None:
        await super().aclose()
        # LimitFilter has no server cursor to release.
        self._channel = None
        self._cookie = None

    def _sort(self, rows: list[tuple[bytes, bytes]], number: int) -> list[tuple[bytes, bytes]]:
        # RemoteNamedCache.entrySet sorts all candidates stably, then
        # extracts one page. Equal values keep the proxy's encounter order.
        reverse = type(self._order) is InverseComparator
        rank = local_order(Extractors.identity())

        def sort_key(row: tuple[bytes, bytes]) -> tuple[bool, Any]:
            # Only intrinsic values have a known Java order. Do not run an
            # application reader on the discarded part of a candidate set.
            value = pof._Reader(row[1], framed=True).root()
            return rank(None, value.value if isinstance(value, pof.Compact) else value)

        rows.sort(key=sort_key, reverse=reverse)
        offset = number * self._size
        return rows[offset : offset + self._size]

    async def _read(self, number: int) -> list[T]:
        cache = self._cache
        deadline = cache._start()
        if self._order is not None and (number + 1) * self._size > op._MAX_ROWS:
            raise ValueError("Extend ordered page prefix exceeds row limit")
        previous = self._channel if number else None
        epoch = self._epoch if previous is not None else cache._query_epoch

        def check() -> None:
            self._check_open()
            cache._check_active()
            if cache._query_epoch != epoch:
                raise ConnectionError("Extend pager invalidated by truncate")
            if asyncio.get_running_loop().time() >= deadline:
                raise TimeoutError("Extend page deadline expired")

        check()
        request = _Limit(
            cache._owner._codec,
            self._selection,
            self._size,
            number,
            self._comparator,
            self._keys_only,
            self._cookie if previous is not None else None,
        ).request()
        page, channel = await cache._exchange(request, deadline, previous, guard=check)
        check()
        channel._check_active()
        rows = page.rows if self._order is None else self._sort(page.rows, number)
        check()
        result = []
        for index, (key, value) in enumerate(rows):
            if index and index % 64 == 0:
                await asyncio.sleep(0)
                check()
                channel._check_active()
            result.append(self._decode(key, value))
        check()
        channel._check_active()
        self._channel, self._epoch, self._cookie = channel, epoch, page.cookie
        return result
