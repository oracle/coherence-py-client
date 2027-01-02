# Copyright (c) 2022, 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

from __future__ import annotations

import asyncio
import sys
import threading
import time
from abc import ABC, abstractmethod
from asyncio import Event
from collections import deque
from datetime import datetime, timezone
from typing import Any, AsyncIterator, Callable, Final, Generic, Optional, Tuple, TypeVar, cast

from google.protobuf.any_pb2 import Any as GrpcAny
from google.protobuf.wrappers_pb2 import BoolValue, BytesValue, Int32Value

from ._aggregate_result import aggregate_decoder
from ._expiry import UNVERIFIED, CacheServiceInfo
from ._pof_query import decode_record, record_mode
from ._processor_result import processor_decoder
from ._query_keys import query_keys
from .aggregator import EntryAggregator, RecordType
from .cache_service_messages_v1_pb2 import EnsureCacheRequest, ExecuteRequest, IndexRequest, KeyOrFilter, KeysOrFilter
from .cache_service_messages_v1_pb2 import MapListenerRequest as V1MapListenerRequest
from .cache_service_messages_v1_pb2 import NamedCacheRequest, NamedCacheRequestType, NamedCacheResponse
from .cache_service_messages_v1_pb2 import PutAllRequest as V1PutAllRequest
from .cache_service_messages_v1_pb2 import PutRequest as V1PutRequest
from .cache_service_messages_v1_pb2 import QueryRequest
from .cache_service_messages_v1_pb2 import ReplaceMappingRequest as V1ReplaceMappingRequest
from .cache_service_messages_v1_pb2 import ResponseType
from .common_messages_v1_pb2 import BinaryKeyAndValue, CollectionOfBytesValues, OptionalValue
from .comparator import Comparator
from .entry import MapEntry
from .extractor import ValueExtractor
from .filter import _EVENT_SELECTORS, Filter, Filters, MapEventFilter, _EncodedEventFilter, _ViewKeys
from .messages_pb2 import (
    AddIndexRequest,
    AggregateRequest,
    ClearRequest,
    ContainsEntryRequest,
    ContainsKeyRequest,
    ContainsValueRequest,
    DestroyRequest,
    Entry,
    EntrySetRequest,
    GetAllRequest,
    GetRequest,
    InvokeAllRequest,
    InvokeRequest,
    IsEmptyRequest,
    IsReadyRequest,
    KeySetRequest,
    MapListenerRequest,
    PageRequest,
    PutAllRequest,
    PutIfAbsentRequest,
    PutRequest,
    RemoveIndexRequest,
    RemoveMappingRequest,
    RemoveRequest,
    ReplaceMappingRequest,
    ReplaceRequest,
    SizeRequest,
    TruncateRequest,
    ValuesRequest,
)
from .processor import EntryProcessor, _PreparedPut, _TimedValue
from .proxy_service_messages_v1_pb2 import InitRequest, ProxyRequest
from .serialization import Serializer, _BulkKeys

_FILTER_REQUIRED: Final[str] = "Filter cannot be None"
_KEYS_FILTERS_EXCLUSIVE: Final[str] = "keys and filter are mutually exclusive"

E = TypeVar("E")
K = TypeVar("K")
R = TypeVar("R")
T = TypeVar("T")
V = TypeVar("V")


def cur_time_millis() -> int:
    """
    :return: the current time, in millis, since epoch
    """
    return time.time_ns() // 1_000_000


def millis_format_date(millis: int) -> str:
    """
    Format the given time in millis to a readable format.

    :param millis: the millis time to format
    :return: the formatted date
    """
    dt = datetime.fromtimestamp(millis / 1000, timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%f")


class Dispatcher(ABC):
    def __init__(self, timeout: float):
        super().__init__()
        self._timeout: float = timeout

    @abstractmethod
    async def dispatch(self, stream_handler: Any) -> None:
        pass


class ResponseTransformer(ABC, Generic[T]):
    def __init__(self, serializer: Serializer):
        self._serializer = serializer

    @abstractmethod
    def transform(self, response: NamedCacheResponse) -> T:
        pass

    @property
    def serializer(self) -> Serializer:
        return self._serializer


class ScalarResultProducer(ABC, Generic[T]):
    @abstractmethod
    def result(self) -> T:
        pass


class KeyValueTransformer(ResponseTransformer[MapEntry[K, V]]):
    def __init__(
        self,
        serializer: Serializer,
        *,
        control_result: Callable[[bytes], Any] | None = None,
        retain_value: bool = False,
        keys: _BulkKeys | None = None,
    ):
        super().__init__(serializer)
        self._control_result = control_result
        self._retain_value = retain_value
        self._keys = keys

    def transform(self, response: NamedCacheResponse) -> MapEntry[K, V]:
        from coherence import MapEntry

        binary_key_value = BinaryKeyAndValue()
        if not response.message.Unpack(binary_key_value):
            raise ValueError("Expected BinaryKeyAndValue for entry")
        if self._control_result is not None:
            return MapEntry._from_result(
                self.serializer,
                binary_key_value.key,
                binary_key_value.value,
                keys=self._keys,
                decode=self._control_result,
            )
        return MapEntry._from_wire(
            self.serializer,
            binary_key_value.key,
            binary_key_value.value,
            retain_value=self._retain_value,
            keys=self._keys,
        )


class ValueTransformer(ResponseTransformer[V]):
    def __init__(
        self,
        serializer: Serializer,
        *,
        control_result: Callable[[bytes], Any] | None = None,
        expected_key: bytes | None = None,
    ):
        super().__init__(serializer)
        self._expected_key = expected_key
        self._control_result = control_result

    def transform(self, response: NamedCacheResponse) -> V:
        binary_key_value = BinaryKeyAndValue()
        if not response.message.Unpack(binary_key_value):
            raise ValueError("Expected BinaryKeyAndValue for entry value")
        if self._expected_key is not None and self.serializer._key_identity(
            binary_key_value.key
        ) != self.serializer._key_identity(self._expected_key):
            raise ValueError("Unexpected key in Invoke reply")
        if self._control_result is not None:
            return self._control_result(binary_key_value.value)
        return self.serializer.deserialize(binary_key_value.value)


class OptionalValueTransformer(ResponseTransformer[Optional[T]]):
    def __init__(self, serializer: Serializer, default: Optional[T] = None):
        super().__init__(serializer)
        self._default = default

    def transform(self, response: NamedCacheResponse) -> Optional[T]:
        optional_value = OptionalValue()
        if not response.message.Unpack(optional_value):
            raise ValueError("Expected OptionalValue for get")
        if optional_value.present:
            return self.serializer.deserialize(optional_value.value)
        return self._default


class IntValueTransformer(ResponseTransformer[int]):
    def __init__(self, serializer: Serializer):
        super().__init__(serializer)

    def transform(self, response: NamedCacheResponse) -> int:
        value = Int32Value()
        if not response.message.Unpack(value):
            raise ValueError("Expected Int32Value for cache size")
        return value.value


class BoolValueTransformer(ResponseTransformer[bool]):
    def __init__(self, serializer: Serializer):
        super().__init__(serializer)

    def transform(self, response: NamedCacheResponse) -> bool:
        bool_value = BoolValue()
        if not response.message.Unpack(bool_value):
            raise ValueError("Expected BoolValue for cache response")
        return bool_value.value


class BytesValueTransformer(ResponseTransformer[Optional[T]]):
    def __init__(
        self,
        serializer: Serializer,
        *,
        control_result: bool = False,
        record_type: RecordType | None = None,
        aggregate: Callable[[bytes], Any] | None = None,
    ):
        super().__init__(serializer)
        self._control_result = control_result
        self._record_type = record_type
        self._aggregate = aggregate

    def transform(self, response: NamedCacheResponse) -> Optional[T]:
        bytes_value = BytesValue()
        if not response.message.Unpack(bytes_value):
            raise ValueError("Expected BytesValue for binary result")
        if self._aggregate is not None:
            return cast(T, self._aggregate(bytes_value.value))
        if self._record_type is not None:
            return cast(T, decode_record(bytes_value.value, self._record_type))
        if not bytes_value.value:
            return None
        result: T = (
            self.serializer.deserialize_result(bytes_value.value)
            if self._control_result
            else self.serializer.deserialize(bytes_value.value)
        )
        return result


def _key_frame(response: NamedCacheResponse) -> bytes:
    result = BytesValue()
    if not response.message.Unpack(result):
        raise ValueError("Expected BytesValue for key")
    return result.value


class _KeyFrameTransformer(ResponseTransformer[bytes]):
    def transform(self, response: NamedCacheResponse) -> bytes:
        return _key_frame(response)


class KeyTransformer(ResponseTransformer[K]):
    def transform(self, response: NamedCacheResponse) -> K:
        return self.serializer.deserialize_key(_key_frame(response))


class _QueryKeyTransformer(ResponseTransformer[Any]):
    def __init__(self, serializer: Serializer, frames: tuple[bytes, ...], *, raw: bool = False):
        super().__init__(serializer)
        self._keys = _BulkKeys(serializer, frames)
        self._raw = raw

    def transform(self, response: NamedCacheResponse) -> Any:
        frame = _key_frame(response)
        if self._raw:
            self._keys.check(frame)
            return frame
        return self._keys.decode(frame)


class _QueryValueTransformer(KeyValueTransformer[K, V]):
    def transform(self, response: NamedCacheResponse) -> Any:
        return super().transform(response).value


class CookieTransformer(ResponseTransformer[bytes]):
    def transform(self, response: NamedCacheResponse) -> bytes:
        bytes_value = BytesValue()
        if not response.message.Unpack(bytes_value):
            raise ValueError("Expected a paging cookie")
        return bytes_value.value


class CacheIdTransformer(ResponseTransformer[int]):

    def transform(self, response: NamedCacheResponse) -> int:
        if response.cacheId <= 0 or response.HasField("message"):
            raise ValueError("Expected an assigned cache ID without a payload")
        return response.cacheId


class ResponseObserver(ABC):
    def __init__(self, request: ProxyRequest):
        if request is None:
            raise ValueError("Request cannot be None")

        self._request: ProxyRequest = request
        self._waiter: Event = Event()
        self._complete: bool = False
        self._error: Optional[Exception] = None

    @abstractmethod
    def _next(self, response: NamedCacheResponse) -> None:
        pass

    def _err(self, error: Exception) -> None:
        self._error = error
        self._done()

    def _done(self) -> None:
        self._complete = True
        self._waiter.set()

    @property
    def id(self) -> int:
        return self._request.id


class UnaryDispatcher(ResponseObserver, Dispatcher, ScalarResultProducer[T]):
    def __init__(
        self,
        timeout: float,
        request: ProxyRequest,
        transformer: Optional[ResponseTransformer[T]] = None,
        *,
        cache_id: int,
        expiry: CacheServiceInfo | None = None,
    ):
        self._expiry = expiry
        ResponseObserver.__init__(self, request)
        Dispatcher.__init__(self, timeout)
        self._transformer = transformer
        self._cache_id = cache_id
        self._received = False
        self._result: T | None = None

    def _next(self, response: NamedCacheResponse) -> None:
        if self._complete:
            return
        if self._transformer is None:
            raise ValueError("Unexpected result for acknowledgement-only cache request")
        if self._received:
            raise ValueError("Multiple results for unary cache request")
        if response.type != ResponseType.Message:
            raise ValueError("Expected cache response of type Message")
        # The Java proxy omits cacheId for some replies. EnsureCache assigns a new ID.
        if self._cache_id and response.cacheId not in (0, self._cache_id):
            raise ValueError("Unexpected cache ID in unary response")
        self._result = self._transformer.transform(response)
        # A decoded null is still a result. Only Complete can confirm it.
        self._received = True

    def _done(self) -> None:
        if self._error is None and self._transformer is not None and not self._received:
            self._error = ValueError("Missing result for unary cache request")
        super()._done()

    async def dispatch(self, stream_handler: Any) -> None:
        from . import _TIMEOUT_CONTEXT_VAR

        assert self._complete is False

        if self._expiry is not None and stream_handler._session.options.guarded_cache_operations is True:
            from .capabilities import _dispatch_expiry

            await _dispatch_expiry(self, stream_handler)
            return

        stream_handler.register_observer(self)

        async def _dispatch_and_wait() -> None:
            await stream_handler.send_proxy_request(self._request)

            await self._waiter.wait()

            if self._error is not None:
                raise self._error

        try:
            await asyncio.wait_for(_dispatch_and_wait(), _TIMEOUT_CONTEXT_VAR.get(self._timeout))
        except BaseException:
            stream_handler.deregister_observer(self)
            raise

    def result(self) -> T:
        if not self._complete:
            raise RuntimeError("Unary cache request has not completed")
        if self._error is not None:
            raise self._error
        return cast(T, self._result)


class QueryIterator(AsyncIterator[T]):
    """Single-consumer results from keys, entries or values, including paged queries."""

    _retain_partial_batch = True

    @abstractmethod
    async def aclose(self) -> None:
        """Discard unread rows and retire this request. Repeated calls are harmless."""
        ...


class StreamingDispatcher(ResponseObserver, Dispatcher, QueryIterator[T]):
    # The reader serves every request on the subchannel and must never wait for a consumer.
    _MAX_BUFFERED_RESULTS = 1024

    def __init__(self, timeout: float, request: ProxyRequest, transformer: ResponseTransformer[T]):
        ResponseObserver.__init__(self, request)
        Dispatcher.__init__(self, timeout)
        self._transformer = transformer
        self._results: deque[T] = deque()
        self._stream_handler: Any = None
        self._expires_at: float
        self._page_send: asyncio.Task[None] | None = None
        self._deadline: Optional[asyncio.TimerHandle] = None
        self._closed = False
        self._on_terminal: Callable[[bool], None] | None = None
        self._empty_query = False

    def _next(self, response: NamedCacheResponse) -> None:
        if self._complete:
            return
        if len(self._results) >= self._MAX_BUFFERED_RESULTS:
            self._err(BufferError(f"Response buffer full for request {self.id}, results are incomplete"))
            return

        try:
            self._results.append(self._transformer.transform(response))
        except Exception as error:
            self._err(error)
            return
        self._waiter.set()

    def _err(self, error: Exception) -> None:
        if not self._complete:
            super()._err(error)

    def _done(self) -> None:
        if self._complete:
            return
        if self._deadline is not None:
            self._deadline.cancel()
            self._deadline = None
        if self._stream_handler is not None:
            self._stream_handler.deregister_observer(self)
        super()._done()
        if self._on_terminal is not None:
            callback, self._on_terminal = self._on_terminal, None
            callback(self._closed or self._error is not None)

    async def dispatch(self, stream_handler: Any) -> None:
        from . import _TIMEOUT_CONTEXT_VAR

        if self._empty_query:
            self._done()
            return

        self._stream_handler = stream_handler
        self._expires_at = asyncio.get_running_loop().time() + _TIMEOUT_CONTEXT_VAR.get(self._timeout)
        try:
            await self._send_request()
        except asyncio.CancelledError:
            await self.aclose()
            raise

    async def _send_request(self) -> None:
        loop = asyncio.get_running_loop()
        if loop.time() >= self._expires_at:
            self._err(TimeoutError())
            return

        self._stream_handler.register_observer(self)
        try:
            async with asyncio.timeout_at(self._expires_at):
                await self._stream_handler.send_proxy_request(self._request)
        except Exception as error:
            self._err(error)

        # A response can finish while the write is still in progress. Otherwise
        # expire the observer even if the caller never starts iterating.
        if not self._complete:
            self._deadline = loop.call_at(self._expires_at, self._err, TimeoutError())

    def _next_request(self) -> Optional[ProxyRequest]:
        return None

    async def aclose(self) -> None:
        """Stop receiving results immediately when the consumer leaves early."""
        if self._closed:
            return
        self._closed = True
        self._results.clear()
        self._done()
        if self._page_send is not None:
            self._page_send.cancel()

    async def __anext__(self) -> T:
        try:
            while not self._closed:
                # Completion and failure are separate from the buffer so that even
                # a full buffer can be drained before reporting the terminal state.
                if self._results:
                    return self._results.popleft()
                if self._complete:
                    if self._error is not None:
                        raise self._error
                    request = self._next_request()
                    if request is None:
                        self._closed = True
                        break
                    self._request = request
                    self._complete = False
                    # Close may race with a continuation waiting for the shared
                    # writer. Cancel only that wait, never the consumer's task.
                    self._page_send = asyncio.create_task(self._send_request())
                    try:
                        await self._page_send
                    except asyncio.CancelledError:
                        task = asyncio.current_task()
                        if not self._closed or (task and task.cancelling()):
                            raise
                    finally:
                        self._page_send = None
                else:
                    self._waiter.clear()
                    await self._waiter.wait()
        except BaseException:
            # Cancellation or a failed page transition must also end iteration.
            await self.aclose()
            raise
        raise StopAsyncIteration


class PagingDispatcher(StreamingDispatcher[T]):
    def __init__(
        self,
        timeout: float,
        request: ProxyRequest,
        request_creator: Callable[[bytes], ProxyRequest],
        transformer: ResponseTransformer[T],
    ):
        super().__init__(timeout, request, transformer)
        self._cookie_transformer = CookieTransformer(transformer.serializer)
        self._request_creator = request_creator
        self._cookie: Optional[bytes] = None

    def _next(self, response: NamedCacheResponse) -> None:
        if self._complete:
            return
        if self._cookie is None:
            try:
                self._cookie = self._cookie_transformer.transform(response)
            except Exception as error:
                self._err(error)
        else:
            super()._next(response)

    def _next_request(self) -> Optional[ProxyRequest]:
        # Request another page only after the current page has been consumed.
        if self._cookie is None:
            raise ValueError("Missing paging cookie")
        if not self._cookie:
            return None
        request = self._request_creator(self._cookie)
        self._cookie = None
        return request


def _listener_filter(serializer: Serializer, target: Filter | _EncodedEventFilter) -> bytes:
    if isinstance(target, _EncodedEventFilter):
        return target.data
    if not isinstance(target, (MapEventFilter, *_EVENT_SELECTORS)):
        target = MapEventFilter.from_filter(target)
    return serializer.serialize_control(target)


def _execution_filter(serializer: Serializer, predicate: Filter, *, view_query: bool = False) -> bytes:
    if isinstance(predicate, _EVENT_SELECTORS):
        raise ValueError("Event selector requires a standalone listener")
    # Only internal view queries can carry a view's InKeySetFilter.
    return serializer._serialize_predicate(predicate, query=view_query)


def _put_value(serializer: Serializer, key: bytes, value: Any) -> bytes:
    if isinstance(value, _TimedValue):
        if value.key != key:
            raise ValueError("View target changed after preflight")
        return value.frame
    return serializer.serialize(value)


def _put_entries(serializer: Serializer, entries: dict[K, V]) -> list[tuple[bytes, bytes]]:
    # Own the entry order and value references before application key or value
    # writers can change the caller's dictionary. Bind every key before values.
    items = tuple(entries.items())
    frames = serializer.serialize_keys(key for key, _ in items)
    return [(frame, serializer.serialize(value)) for frame, (_, value) in zip(frames, items, strict=True)]


def _invoke_parts(serializer: Serializer, key: Any, processor: EntryProcessor[Any]) -> tuple[bytes, bytes]:
    frame = serializer.serialize_key(key)
    if isinstance(processor, _PreparedPut):
        if frame != processor.key:
            raise ValueError("View target changed after preflight")
        return frame, processor.agent
    return frame, serializer.serialize_control(processor)


class RequestFactory:
    def __init__(self, cache_name: str, scope: str, serializer: Serializer) -> None:
        self._cache_name: str = cache_name
        self._scope: str = scope
        self._serializer: Serializer = serializer
        self.__uidPrefix: str = "-" + cache_name + "-" + str(time.time_ns())
        self.__next_request_id: int = 0
        self.__next_filter_id: int = 0

    @property
    def serializer(self) -> Serializer:
        return self._serializer

    def put_request(self, key: K, value: V, ttl: int = -1) -> PutRequest:
        frame = self._serializer.serialize_key(key)
        p = PutRequest(
            scope=self._scope,
            cache=self._cache_name,
            format=self._serializer.format,
            key=frame,
            value=_put_value(self._serializer, frame, value),
            ttl=ttl,
        )
        return p

    def get_request(self, key: K) -> GetRequest:
        g = GetRequest(
            scope=self._scope,
            cache=self._cache_name,
            format=self._serializer.format,
            key=self._serializer.serialize_key(key),
        )
        return g

    def get_all_request(self, keys: set[K]) -> GetAllRequest:
        if keys is None:
            raise ValueError("Must specify a set of keys")

        get_all: GetAllRequest = GetAllRequest(
            scope=self._scope, cache=self._cache_name, format=self._serializer.format
        )

        get_all.key.extend(self._serializer._read_keys(keys))

        return get_all

    def put_if_absent_request(self, key: K, value: V, ttl: int = -1) -> PutIfAbsentRequest:
        p = PutIfAbsentRequest(
            scope=self._scope,
            cache=self._cache_name,
            format=self._serializer.format,
            key=self._serializer.serialize_key(key),
            value=self._serializer.serialize(value),
            ttl=ttl,
        )
        return p

    def put_all_request(self, map: dict[K, V], ttl: Optional[int] = 0) -> PutAllRequest:
        entry_list = [Entry(key=key, value=value) for key, value in _put_entries(self._serializer, map)]
        p = PutAllRequest(
            scope=self._scope, cache=self._cache_name, format=self._serializer.format, entry=entry_list, ttl=ttl
        )
        return p

    def clear_request(self) -> ClearRequest:
        r = ClearRequest(scope=self._scope, cache=self._cache_name)
        return r

    def destroy_request(self) -> DestroyRequest:
        r = DestroyRequest(scope=self._scope, cache=self._cache_name)
        return r

    def truncate_request(self) -> TruncateRequest:
        r = TruncateRequest(scope=self._scope, cache=self._cache_name)
        return r

    def remove_request(self, key: K) -> RemoveRequest:
        r = RemoveRequest(
            scope=self._scope,
            cache=self._cache_name,
            format=self._serializer.format,
            key=self._serializer.serialize_key(key),
        )
        return r

    def remove_mapping_request(self, key: K, value: V) -> RemoveMappingRequest:
        r = RemoveMappingRequest(
            scope=self._scope,
            cache=self._cache_name,
            format=self._serializer.format,
            key=self._serializer.serialize_key(key),
            value=self._serializer.serialize(value),
        )
        return r

    def replace_request(self, key: K, value: V) -> ReplaceRequest:
        r = ReplaceRequest(
            scope=self._scope,
            cache=self._cache_name,
            format=self._serializer.format,
            key=self._serializer.serialize_key(key),
            value=self._serializer.serialize(value),
        )
        return r

    def replace_mapping_request(self, key: K, old_value: V, new_value: V) -> ReplaceMappingRequest:
        r = ReplaceMappingRequest(
            scope=self._scope,
            cache=self._cache_name,
            format=self._serializer.format,
            key=self._serializer.serialize_key(key),
            previousValue=self._serializer.serialize(old_value),
            newValue=self._serializer.serialize(new_value),
        )
        return r

    def contains_entry_request(self, key: K, value: V) -> ContainsEntryRequest:
        return ContainsEntryRequest(
            scope=self._scope,
            cache=self._cache_name,
            format=self._serializer.format,
            key=self._serializer.serialize_key(key),
            value=self._serializer.serialize(value),
        )

    def contains_key_request(self, key: K) -> ContainsKeyRequest:
        r = ContainsKeyRequest(
            scope=self._scope,
            cache=self._cache_name,
            format=self._serializer.format,
            key=self._serializer.serialize_key(key),
        )
        return r

    def contains_value_request(self, value: V) -> ContainsValueRequest:
        r = ContainsValueRequest(
            scope=self._scope,
            cache=self._cache_name,
            format=self._serializer.format,
            value=self._serializer.serialize(value),
        )
        return r

    def is_empty_request(self) -> IsEmptyRequest:
        r = IsEmptyRequest(scope=self._scope, cache=self._cache_name)
        return r

    def is_ready_request(self) -> IsReadyRequest:
        r = IsReadyRequest(scope=self._scope, cache=self._cache_name)
        return r

    def size_request(self) -> SizeRequest:
        r = SizeRequest(scope=self._scope, cache=self._cache_name)
        return r

    def invoke_request(self, key: K, processor: EntryProcessor[R]) -> InvokeRequest:
        frame, agent = _invoke_parts(self._serializer, key, processor)
        r = InvokeRequest(
            scope=self._scope,
            cache=self._cache_name,
            format=self._serializer.format,
            processor=agent,
            key=frame,
        )
        return r

    def invoke_all_request(
        self,
        processor: EntryProcessor[R],
        keys: Optional[set[K] | tuple[K, ...]] = None,
        filter: Optional[Filter] = None,
        *,
        _view_query: bool = False,
    ) -> InvokeAllRequest:
        if keys is not None and filter is not None:
            raise ValueError(_KEYS_FILTERS_EXCLUSIVE)

        r = InvokeAllRequest(
            scope=self._scope,
            cache=self._cache_name,
            format=self._serializer.format,
            processor=self._serializer.serialize_control(processor),
        )

        self._execution_target(r, keys, filter, view_query=_view_query)
        return r

    def aggregate_request(
        self, aggregator: EntryAggregator[R], keys: Optional[set[K]] = None, filter: Optional[Filter] = None
    ) -> AggregateRequest:
        if keys is not None and filter is not None:
            raise ValueError(_KEYS_FILTERS_EXCLUSIVE)
        record_mode(aggregator, self._serializer.format, filter.frames if isinstance(filter, _ViewKeys) else keys)

        r: AggregateRequest = AggregateRequest(
            scope=self._scope,
            cache=self._cache_name,
            format=self._serializer.format,
            aggregator=self._serializer.serialize_control(aggregator),
        )

        if isinstance(filter, _ViewKeys):
            self._execution_target(r, None, filter.predicate, view_query=True)
        else:
            self._execution_target(r, keys, filter)
        return r

    def _execution_target(
        self,
        request: InvokeAllRequest | AggregateRequest,
        keys: set[K] | tuple[K, ...] | None,
        predicate: Filter | None,
        *,
        view_query: bool = False,
    ) -> None:
        if keys is not None:
            request.keys.extend(self._serializer.serialize_keys(keys))
            if request.keys:
                return
            # v0 repeated keys have no presence bit. An empty list without
            # a filter would select every entry, just like an omitted selector.
            predicate = Filters.never()
        if predicate is not None:
            request.filter = _execution_filter(self._serializer, predicate, view_query=view_query)

    def values_request(self, filter: Optional[Filter] = None, comparator: Optional[Comparator] = None) -> ValuesRequest:
        if filter is None and comparator is not None:
            raise ValueError(_FILTER_REQUIRED)

        r: ValuesRequest = ValuesRequest(
            scope=self._scope,
            cache=self._cache_name,
            format=self._serializer.format,
        )

        if filter is not None:
            r.filter = self._serializer._serialize_predicate(filter, query=True)

        if comparator is not None:
            r.comparator = self._serializer._serialize_comparator(comparator)

        return r

    def keys_request(self, filter: Optional[Filter] = None) -> KeySetRequest:
        r: KeySetRequest = KeySetRequest(
            scope=self._scope,
            cache=self._cache_name,
            format=self._serializer.format,
        )

        if filter is not None:
            r.filter = self._serializer._serialize_predicate(filter, query=True)

        return r

    def entries_request(
        self, filter: Optional[Filter] = None, comparator: Optional[Comparator] = None
    ) -> EntrySetRequest:
        if filter is None and comparator is not None:
            raise ValueError(_FILTER_REQUIRED)

        r: EntrySetRequest = EntrySetRequest(
            scope=self._scope,
            cache=self._cache_name,
            format=self._serializer.format,
        )

        if filter is not None:
            r.filter = self._serializer._serialize_predicate(filter, query=True)

        if comparator is not None:
            r.comparator = self._serializer._serialize_comparator(comparator)

        return r

    def page_request(self, cookie: bytes) -> PageRequest:
        """
        Creates a gRPC PageRequest.

        :param cookie: the cookie used for paging
        :return: a new PageRequest
        """

        r: PageRequest = PageRequest(
            scope=self._scope, cache=self._cache_name, format=self._serializer.format, cookie=cookie
        )

        return r

    def map_listener_request(
        self,
        subscribe: bool,
        lite: bool = False,
        *,
        key: Optional[K] = None,
        filter: Filter | _EncodedEventFilter | None = None,
        key_frame: bytes | None = None,
    ) -> MapListenerRequest:
        """Creates a gRPC generated MapListenerRequest"""

        if key is not None:
            key_frame = self._serializer.serialize_key(key)
        if key_frame is None and filter is None:
            raise AssertionError("Must specify a key or a filter")

        request: MapListenerRequest = MapListenerRequest(
            cache=self._cache_name, scope=self._scope, format=self._serializer.format
        )

        request.lite = lite
        request.subscribe = subscribe
        request.uid = self.__generate_next_request_id("key" if key is not None else "filter")
        request.trigger = bytes()
        request.priming = False

        if key_frame is not None:  # registering a key listener
            # noinspection PyUnresolvedReferences
            request.type = MapListenerRequest.RequestType.KEY
            request.key = key_frame
        else:  # registering a Filter listener
            # noinspection PyUnresolvedReferences
            request.type = MapListenerRequest.RequestType.FILTER
            self.__next_filter_id += 1
            request.filterId = self.__next_filter_id
            assert filter is not None
            request.filter = _listener_filter(self._serializer, filter)

        return request

    def map_event_subscribe(self) -> MapListenerRequest:
        request: MapListenerRequest = MapListenerRequest(
            cache=self._cache_name, scope=self._scope, format=self._serializer.format
        )
        request.uid = self.__generate_next_request_id("init")
        request.subscribe = True
        # noinspection PyUnresolvedReferences
        request.type = MapListenerRequest.RequestType.INIT

        return request

    def __generate_next_request_id(self, prefix: str) -> str:
        """Generates a prefix map-specific prefix when starting a MapEvent gRPC stream."""
        self.__next_request_id += 1
        return prefix + self.__uidPrefix + str(self.__next_request_id)

    def add_index_request(
        self, extractor: ValueExtractor[T, E], ordered: bool = False, comparator: Optional[Comparator] = None
    ) -> AddIndexRequest:
        r = AddIndexRequest(
            scope=self._scope,
            cache=self._cache_name,
            format=self._serializer.format,
            extractor=self._serializer._serialize_index(extractor),
        )
        r.sorted = ordered

        if comparator is not None:
            r.comparator = self._serializer._serialize_comparator(comparator)

        return r

    def remove_index_request(self, extractor: ValueExtractor[T, E]) -> RemoveIndexRequest:
        r = RemoveIndexRequest(
            scope=self._scope,
            cache=self._cache_name,
            format=self._serializer.format,
            extractor=self._serializer._serialize_index(extractor),
        )

        return r


class RequestIdGenerator:
    _generator = None

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counter = 0

    @classmethod
    def generator(cls) -> RequestIdGenerator:
        if RequestIdGenerator._generator is None:
            RequestIdGenerator._generator = RequestIdGenerator()
        return RequestIdGenerator._generator

    @classmethod
    def next(cls) -> int:
        generator = cls.generator()
        with generator._lock:
            if generator._counter == sys.maxsize:
                generator._counter = 0
            else:
                generator._counter += 1
            return generator._counter


class RequestFactoryV1:

    def __init__(
        self,
        cache_name: str,
        cache_id: int,
        scope: str,
        serializer: Serializer,
        timeout: Callable[[], float],
        *,
        expiry: Callable[[], CacheServiceInfo] | None = None,
    ) -> None:
        self._expiry = expiry or (lambda: UNVERIFIED)
        self._cache_name: str = cache_name
        self._cache_id: int = cache_id
        self._scope: str = scope
        self._timeout: Callable[[], float] = timeout
        self._serializer: Serializer = serializer

    @property
    def cache_id(self) -> int:
        return self._cache_id

    @cache_id.setter
    def cache_id(self, value: int) -> None:
        self._cache_id = value

    @property
    def request_timeout(self) -> float:
        return self._timeout()

    def _create_named_cache_request(self, request: Any, request_type: NamedCacheRequestType) -> NamedCacheRequest:
        any_cache_request = GrpcAny()
        any_cache_request.Pack(request)

        return NamedCacheRequest(
            type=request_type,
            cacheId=self.cache_id,
            message=any_cache_request,
        )

    def create_proxy_request(self, named_cache_request: NamedCacheRequest) -> ProxyRequest:
        any_named_cache_request = GrpcAny()
        any_named_cache_request.Pack(named_cache_request)
        req_id = RequestIdGenerator.next()
        proxy_request = ProxyRequest(
            id=req_id,
            message=any_named_cache_request,
        )
        return proxy_request

    @staticmethod
    def init_sub_channel(
        scope: str = "",
        serialization_format: str = "json",
        protocol: str = "CacheService",
        protocol_version: int = 1,
        supported_protocol_version: int = 1,
        heartbeat: int = 0,
    ) -> ProxyRequest:
        init_request = InitRequest(
            scope=scope,
            format=serialization_format,
            protocol=protocol,
            protocolVersion=protocol_version,
            supportedProtocolVersion=supported_protocol_version,
            heartbeat=heartbeat,
        )

        return ProxyRequest(id=2, init=init_request)

    def _unary(
        self,
        request: NamedCacheRequest,
        transformer: ResponseTransformer[T] | None = None,
        *,
        expiry: CacheServiceInfo | None = None,
    ) -> UnaryDispatcher[T]:
        if expiry is not None and expiry is not self._expiry():
            raise ConnectionError("CacheService expiry qualification changed during serialization")
        return UnaryDispatcher(
            self.request_timeout,
            self.create_proxy_request(request),
            transformer,
            cache_id=request.cacheId,
            expiry=expiry,
        )

    def _qualified(self, ttl: int | None, *, bulk: bool) -> CacheServiceInfo | None:
        # oracle/coherence#234 and #235. An unqualified proxy can acknowledge
        # null writes or ignore the requested expiry. Check before encoding.
        if ttl is None or ttl == 0:
            return None
        info = self._expiry()
        info._require(ttl, bulk=bulk)
        return info

    def ensure_request(self, cache_name: str) -> UnaryDispatcher[int]:
        cache_request = EnsureCacheRequest(cache=cache_name)

        any_cache_request = GrpcAny()
        any_cache_request.Pack(cache_request)

        named_cache_request = NamedCacheRequest(
            type=NamedCacheRequestType.EnsureCache,
            message=any_cache_request,
        )
        return self._unary(named_cache_request, CacheIdTransformer(self._serializer))

    def put_request(self, key: K, value: V, ttl: int = 0) -> UnaryDispatcher[Optional[V]]:
        frame = self._serializer.serialize_key(key)
        request: NamedCacheRequest = self._create_named_cache_request(
            V1PutRequest(
                key=frame,  # Serialized key
                value=_put_value(self._serializer, frame, value),  # Serialized value
                ttl=ttl,
            ),
            NamedCacheRequestType.Put,
        )

        return self._unary(request, BytesValueTransformer(self._serializer))

    def get_request(self, key: K, default: Optional[V] = None) -> UnaryDispatcher[Optional[V]]:
        request: NamedCacheRequest = self._create_named_cache_request(
            BytesValue(value=self._serializer.serialize_key(key)), NamedCacheRequestType.Get
        )

        return self._unary(request, OptionalValueTransformer(self._serializer, default))

    def get_all_request(self, keys: set[K]) -> StreamingDispatcher[MapEntry[K, V]]:
        if keys is None:
            raise ValueError("Must specify a set of keys")

        frames = self._serializer._read_keys(keys)
        named_cache_request: NamedCacheRequest = self._create_named_cache_request(
            CollectionOfBytesValues(values=frames),
            NamedCacheRequestType.GetAll,
        )

        return StreamingDispatcher(
            self.request_timeout,
            self.create_proxy_request(named_cache_request),
            KeyValueTransformer(self._serializer, keys=_BulkKeys(self._serializer, frames)),
        )

    def put_if_absent_request(self, key: K, value: V, ttl: int = 0) -> UnaryDispatcher[Optional[V]]:
        permission = self._qualified(ttl, bulk=False)
        request: NamedCacheRequest = self._create_named_cache_request(
            V1PutRequest(
                key=self._serializer.serialize_key(key),  # Serialized key
                value=self._serializer.serialize(value),  # Serialized value
                ttl=ttl,
            ),
            NamedCacheRequestType.PutIfAbsent,
        )

        return self._unary(request, BytesValueTransformer(self._serializer), expiry=permission)

    def put_all_request(self, kv_map: dict[K, V], ttl: Optional[int] = 0) -> UnaryDispatcher[None]:
        permission = self._qualified(ttl, bulk=True)
        request: NamedCacheRequest = self._create_named_cache_request(
            V1PutAllRequest(
                entries=[BinaryKeyAndValue(key=k, value=v) for k, v in _put_entries(self._serializer, kv_map)],
                ttl=ttl,
            ),
            NamedCacheRequestType.PutAll,
        )

        return self._unary(request, expiry=permission)

    def clear_request(self) -> Dispatcher:
        named_cache_request = NamedCacheRequest(
            type=NamedCacheRequestType.Clear,
            cacheId=self.cache_id,
        )
        return self._unary(named_cache_request)

    def destroy_request(self) -> Dispatcher:
        named_cache_request: NamedCacheRequest = NamedCacheRequest(
            type=NamedCacheRequestType.Destroy,
            cacheId=self.cache_id,
        )

        return self._unary(named_cache_request)

    def truncate_request(self) -> Dispatcher:
        named_cache_request: NamedCacheRequest = NamedCacheRequest(
            type=NamedCacheRequestType.Truncate,
            cacheId=self.cache_id,
        )
        return self._unary(named_cache_request)

    def remove_request(self, key: K) -> UnaryDispatcher[Optional[V]]:
        named_cache_request: NamedCacheRequest = self._create_named_cache_request(
            BytesValue(value=self._serializer.serialize_key(key)), NamedCacheRequestType.Remove
        )

        return self._unary(
            named_cache_request,
            BytesValueTransformer(self._serializer),
        )

    def remove_mapping_request(self, key: K, value: V) -> UnaryDispatcher[bool]:
        named_cache_request: NamedCacheRequest = self._create_named_cache_request(
            BinaryKeyAndValue(key=self._serializer.serialize_key(key), value=self._serializer.serialize(value)),
            NamedCacheRequestType.RemoveMapping,
        )

        return self._unary(named_cache_request, BoolValueTransformer(self._serializer))

    def replace_request(self, key: K, value: V) -> UnaryDispatcher[Optional[V]]:
        named_cache_request: NamedCacheRequest = self._create_named_cache_request(
            BinaryKeyAndValue(key=self._serializer.serialize_key(key), value=self._serializer.serialize(value)),
            NamedCacheRequestType.Replace,
        )

        return self._unary(
            named_cache_request,
            BytesValueTransformer(self._serializer),
        )

    def replace_mapping_request(self, key: K, old_value: V, new_value: V) -> UnaryDispatcher[bool]:
        named_cache_request: NamedCacheRequest = self._create_named_cache_request(
            V1ReplaceMappingRequest(
                key=self._serializer.serialize_key(key),
                previousValue=self._serializer.serialize(old_value),
                newValue=self._serializer.serialize(new_value),
            ),
            NamedCacheRequestType.ReplaceMapping,
        )

        return self._unary(named_cache_request, BoolValueTransformer(self._serializer))

    def contains_entry_request(self, key: K, value: V) -> UnaryDispatcher[bool]:
        request = self._create_named_cache_request(
            BinaryKeyAndValue(key=self._serializer.serialize_key(key), value=self._serializer.serialize(value)),
            NamedCacheRequestType.ContainsEntry,
        )
        return self._unary(request, BoolValueTransformer(self._serializer))

    def contains_key_request(self, key: K) -> UnaryDispatcher[bool]:
        named_cache_request = self._create_named_cache_request(
            BytesValue(value=self._serializer.serialize_key(key)), NamedCacheRequestType.ContainsKey
        )

        return self._unary(named_cache_request, BoolValueTransformer(self._serializer))

    def contains_value_request(self, value: V) -> UnaryDispatcher[bool]:
        named_cache_request = self._create_named_cache_request(
            BytesValue(value=self._serializer.serialize(value)), NamedCacheRequestType.ContainsValue
        )

        return self._unary(named_cache_request, BoolValueTransformer(self._serializer))

    def is_empty_request(self) -> UnaryDispatcher[bool]:
        named_cache_request = NamedCacheRequest(
            type=NamedCacheRequestType.IsEmpty,
            cacheId=self.cache_id,
        )

        return self._unary(named_cache_request, BoolValueTransformer(self._serializer))

    def is_ready_request(self) -> UnaryDispatcher[bool]:
        named_cache_request = NamedCacheRequest(
            type=NamedCacheRequestType.IsReady,
            cacheId=self.cache_id,
        )

        return self._unary(named_cache_request, BoolValueTransformer(self._serializer))

    def size_request(self) -> UnaryDispatcher[int]:
        named_cache_request = NamedCacheRequest(
            type=NamedCacheRequestType.Size,
            cacheId=self.cache_id,
        )

        return self._unary(named_cache_request, IntValueTransformer(self._serializer))

    def invoke_request(self, key: K, processor: EntryProcessor[R]) -> UnaryDispatcher[Optional[R]]:
        frame, agent = _invoke_parts(self._serializer, key, processor)
        named_cache_request: NamedCacheRequest = self._create_named_cache_request(
            ExecuteRequest(
                agent=agent,
                keys=KeysOrFilter(
                    key=frame,
                ),
            ),
            NamedCacheRequestType.Invoke,
        )

        return self._unary(
            named_cache_request,
            ValueTransformer(
                self._serializer, control_result=processor_decoder(processor, self._serializer), expected_key=frame
            ),
        )

    def _write_keys(self, dispatcher: ResponseObserver) -> tuple[bytes, ...]:
        """Read submitted ordinary-write keys without calling application encoders."""
        named = NamedCacheRequest()
        if not dispatcher._request.message.Unpack(named):
            raise ValueError("Expected a prepared cache write")
        if named.type == NamedCacheRequestType.PutAll:
            batch = V1PutAllRequest()
            if named.message.Unpack(batch):
                return tuple(row.key for row in batch.entries)
        elif named.type == NamedCacheRequestType.Remove:
            key = BytesValue()
            if named.message.Unpack(key):
                return (key.value,)
        else:
            kinds = {
                NamedCacheRequestType.Put: V1PutRequest,
                NamedCacheRequestType.PutIfAbsent: V1PutRequest,
                NamedCacheRequestType.RemoveMapping: BinaryKeyAndValue,
                NamedCacheRequestType.Replace: BinaryKeyAndValue,
                NamedCacheRequestType.ReplaceMapping: V1ReplaceMappingRequest,
            }
            kind = kinds.get(named.type)
            if kind is not None:
                payload = kind()
                if named.message.Unpack(payload):
                    return (payload.key,)
        raise ValueError("Expected a prepared keyed cache write")

    def _invoke_keys(self, dispatcher: ResponseObserver) -> tuple[bytes, ...] | None:
        """Read frozen targets without invoking application serializers again."""
        named = NamedCacheRequest()
        execute = ExecuteRequest()
        if not dispatcher._request.message.Unpack(named) or not named.message.Unpack(execute):
            raise ValueError("Expected a prepared cache invocation")
        if execute.keys.HasField("key"):
            return (execute.keys.key,)
        if execute.keys.HasField("keys"):
            return tuple(execute.keys.keys.values)
        return None

    def _bind_invoke(self, dispatcher: ResponseObserver) -> None:
        """Bind a validated invocation after readiness has restored the cache ID."""
        named = NamedCacheRequest()
        if not dispatcher._request.message.Unpack(named):
            raise ValueError("Expected a prepared cache invocation")
        named.cacheId = self.cache_id
        dispatcher._request.message.Pack(named)
        if isinstance(dispatcher, UnaryDispatcher):
            dispatcher._cache_id = self.cache_id

    def invoke_all_request(
        self,
        processor: EntryProcessor[R],
        keys: Optional[set[K] | tuple[K, ...]] = None,
        filter: Optional[Filter] = None,
        *,
        _view_query: bool = False,
    ) -> StreamingDispatcher[MapEntry[K, R]]:
        if keys is not None and filter is not None:
            raise ValueError(_KEYS_FILTERS_EXCLUSIVE)

        if keys is not None:
            cache_request = ExecuteRequest(
                agent=self._serializer.serialize_control(processor),
                keys=KeysOrFilter(
                    keys=CollectionOfBytesValues(
                        values=self._serializer.serialize_keys(keys),
                    ),
                ),
            )
        elif filter is not None:
            cache_request = ExecuteRequest(
                agent=self._serializer.serialize_control(processor),
                keys=KeysOrFilter(
                    filter=_execution_filter(self._serializer, filter, view_query=_view_query),
                ),
            )
        else:
            cache_request = ExecuteRequest(
                agent=self._serializer.serialize_control(processor),
            )

        named_cache_request: NamedCacheRequest = self._create_named_cache_request(
            cache_request, NamedCacheRequestType.Invoke
        )

        return StreamingDispatcher(
            self.request_timeout,
            self.create_proxy_request(named_cache_request),
            KeyValueTransformer(
                self._serializer,
                control_result=processor_decoder(processor, self._serializer),
                # The internal view query already validates its bounded repair set
                # as a unit, as does its v0 counterpart.
                keys=(
                    None
                    if _view_query
                    else _BulkKeys(self._serializer, cache_request.keys.keys.values if keys is not None else None)
                ),
            ),
        )

    def aggregate_request(
        self, aggregator: EntryAggregator[R], keys: Optional[set[K]] = None, filter: Optional[Filter] = None
    ) -> UnaryDispatcher[Optional[R]]:
        if keys is not None and filter is not None:
            raise ValueError(_KEYS_FILTERS_EXCLUSIVE)
        selected = filter.frames if isinstance(filter, _ViewKeys) else None
        mode = record_mode(aggregator, self._serializer.format, selected if selected is not None else keys)

        if keys is not None:
            cache_request = ExecuteRequest(
                agent=self._serializer.serialize_control(aggregator),
                keys=KeysOrFilter(
                    keys=CollectionOfBytesValues(
                        values=self._serializer.serialize_keys(keys),
                    ),
                ),
            )
        elif filter is not None:
            cache_request = ExecuteRequest(
                agent=self._serializer.serialize_control(aggregator),
                keys=KeysOrFilter(
                    filter=(
                        _execution_filter(self._serializer, filter.predicate, view_query=True)
                        if isinstance(filter, _ViewKeys)
                        else _execution_filter(self._serializer, filter)
                    ),
                ),
            )
        else:
            cache_request = ExecuteRequest(
                agent=self._serializer.serialize_control(aggregator),
            )

        named_cache_request: NamedCacheRequest = self._create_named_cache_request(
            cache_request, NamedCacheRequestType.Aggregate
        )
        return self._unary(
            named_cache_request,
            BytesValueTransformer(
                self._serializer,
                control_result=True,
                record_type=mode,
                aggregate=aggregate_decoder(
                    cache_request.agent,
                    self._serializer,
                    cache_request.keys.keys.values if keys is not None else selected,
                    empty_numeric=True,
                ),
            ),
        )

    def _query_request(self, filter: Filter | None, comparator: Comparator | None = None) -> QueryRequest:
        if filter is None and comparator is not None:
            raise ValueError(_FILTER_REQUIRED)
        request = QueryRequest()
        if filter is not None:
            request.filter = self._serializer._serialize_predicate(filter, query=True)
        if comparator is not None:
            request.comparator = self._serializer._serialize_comparator(comparator)
        return request

    def values_request(
        self, filter: Optional[Filter] = None, comparator: Optional[Comparator] = None
    ) -> StreamingDispatcher[V]:
        query = self._query_request(filter, comparator)
        frames = query_keys(self._serializer, query.filter)
        if frames is not None:
            transform: ResponseTransformer[Any] = _QueryValueTransformer(
                self._serializer, keys=_BulkKeys(self._serializer, frames)
            )
            kind = NamedCacheRequestType.QueryEntries
        else:
            transform = BytesValueTransformer(self._serializer)
            kind = NamedCacheRequestType.QueryValues
        return self._query_stream(query, kind, transform, frames)

    def keys_request(self, filter: Optional[Filter] = None) -> StreamingDispatcher[K]:
        return self._key_query(filter, False)

    def key_frames_request(self, filter: Filter) -> StreamingDispatcher[bytes]:
        return self._key_query(filter, True)

    def _query_stream(
        self, query: QueryRequest, kind: Any, transformer: ResponseTransformer[T], frames: tuple[bytes, ...] | None
    ) -> StreamingDispatcher[T]:
        request = self._create_named_cache_request(query, kind)
        stream = StreamingDispatcher(self.request_timeout, self.create_proxy_request(request), transformer)
        stream._empty_query = frames == ()
        return stream

    def _key_query(self, filter: Filter | None, raw: bool) -> StreamingDispatcher[Any]:
        query = self._query_request(filter)
        frames = query_keys(self._serializer, query.filter)
        transformer: ResponseTransformer[Any]
        if frames is not None:
            transformer = _QueryKeyTransformer(self._serializer, frames, raw=raw)
        else:
            transformer = _KeyFrameTransformer(self._serializer) if raw else KeyTransformer(self._serializer)
        return self._query_stream(query, NamedCacheRequestType.QueryKeys, transformer, frames)

    def entries_request(
        self, filter: Optional[Filter] = None, comparator: Optional[Comparator] = None, *, retain_value: bool = False
    ) -> StreamingDispatcher[MapEntry[K, V]]:
        query = self._query_request(filter, comparator)
        frames = query_keys(self._serializer, query.filter)
        transformer: KeyValueTransformer[K, V] = KeyValueTransformer(
            self._serializer,
            retain_value=retain_value,
            keys=_BulkKeys(self._serializer, frames) if frames is not None else None,
        )
        return self._query_stream(query, NamedCacheRequestType.QueryEntries, transformer, frames)

    def page_request(self, keys_only: bool = False, values_only: bool = False) -> PagingDispatcher[T]:
        """
        Creates a gRPC PageRequest.

        :param keys_only: flag indicating interest in only keys
        :param values_only: flag indicating interest in only values
        :return: a new PageRequest
        """
        if keys_only and values_only:
            raise ValueError("keys_only and values_only cannot be True at the same time")

        if keys_only:
            return PagingDispatcher(
                self.request_timeout,
                self._page_of_keys_creator(None),
                self._page_of_keys_creator,
                KeyTransformer(self._serializer),
            )
        elif values_only:
            return PagingDispatcher(
                self.request_timeout,
                self._page_of_entries_creator(None),
                self._page_of_entries_creator,
                ValueTransformer(self._serializer),
            )
        else:
            return PagingDispatcher(
                self.request_timeout,
                self._page_of_entries_creator(None),
                self._page_of_entries_creator,
                KeyValueTransformer(self._serializer),  # type: ignore
            )

    def _page_of_keys_creator(self, cookie: Optional[bytes]) -> ProxyRequest:
        if cookie is None:
            cookie_bytes = BytesValue()
        else:
            cookie_bytes = BytesValue(value=cookie)

        return self.create_proxy_request(
            self._create_named_cache_request(cookie_bytes, NamedCacheRequestType.PageOfKeys)
        )

    def _page_of_entries_creator(self, cookie: Optional[bytes]) -> ProxyRequest:
        if cookie is None:
            cookie_bytes = BytesValue()
        else:
            cookie_bytes = BytesValue(value=cookie)

        return self.create_proxy_request(
            self._create_named_cache_request(cookie_bytes, NamedCacheRequestType.PageOfEntries)
        )

    def map_listener_request(
        self,
        subscribe: bool,
        lite: bool = False,
        sync: bool = False,
        priming: bool = False,
        *,
        key: Optional[K] = None,
        filter: Filter | _EncodedEventFilter | None = None,
        filter_id: int = -1,
        key_frame: bytes | None = None,
    ) -> Tuple[UnaryDispatcher[Any], ProxyRequest, int]:
        """Creates a gRPC generated MapListenerRequest"""

        if key is not None:
            key_frame = self._serializer.serialize_key(key)
        if key_frame is None and filter is None:
            raise AssertionError("Must specify a key or a filter")

        if key_frame is None:  # registering a Filter listener
            assert filter is not None
            listener_request: V1MapListenerRequest = V1MapListenerRequest(
                subscribe=subscribe,
                lite=lite,
                synchronous=sync,
                priming=priming,
                filterId=RequestIdGenerator.next() if filter_id == -1 else filter_id,
                keyOrFilter=KeyOrFilter(filter=_listener_filter(self._serializer, filter)),
            )
        else:  # registering a key listener
            listener_request = V1MapListenerRequest(
                subscribe=subscribe,
                lite=lite,
                synchronous=sync,
                priming=priming,
                keyOrFilter=KeyOrFilter(key=key_frame),
            )

        named_cache_request: NamedCacheRequest = self._create_named_cache_request(
            listener_request, NamedCacheRequestType.MapListener
        )
        dispatcher: UnaryDispatcher[Any] = self._unary(named_cache_request)
        return dispatcher, dispatcher._request, listener_request.filterId

    def add_index_request(
        self, extractor: ValueExtractor[T, E], ordered: bool = False, comparator: Optional[Comparator] = None
    ) -> Dispatcher:
        request = IndexRequest(add=True, extractor=self._serializer._serialize_index(extractor), sorted=ordered)
        if comparator is not None:
            request.comparator = self._serializer._serialize_comparator(comparator)
        named_cache_request = self._create_named_cache_request(request, NamedCacheRequestType.Index)

        return self._unary(named_cache_request)

    def remove_index_request(self, extractor: ValueExtractor[T, E]) -> Dispatcher:
        named_cache_request: NamedCacheRequest = self._create_named_cache_request(
            IndexRequest(
                add=False,
                extractor=self._serializer._serialize_index(extractor),
            ),
            NamedCacheRequestType.Index,
        )

        return self._unary(named_cache_request)
