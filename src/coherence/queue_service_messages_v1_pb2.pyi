import coherence.common_messages_v1_pb2 as _common_messages_v1_pb2
from google.protobuf import any_pb2 as _any_pb2
from google.protobuf import empty_pb2 as _empty_pb2
from google.protobuf import timestamp_pb2 as _timestamp_pb2
from google.protobuf import wrappers_pb2 as _wrappers_pb2
from google.protobuf.internal import enum_type_wrapper as _enum_type_wrapper
from google.protobuf import descriptor as _descriptor
from google.protobuf import message as _message
from collections.abc import Mapping as _Mapping
from typing import ClassVar as _ClassVar, Optional as _Optional, Union as _Union

DESCRIPTOR: _descriptor.FileDescriptor

class NamedQueueRequestType(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    Unknown: _ClassVar[NamedQueueRequestType]
    Clear: _ClassVar[NamedQueueRequestType]
    Destroy: _ClassVar[NamedQueueRequestType]
    EnsureQueue: _ClassVar[NamedQueueRequestType]
    IsEmpty: _ClassVar[NamedQueueRequestType]
    IsReady: _ClassVar[NamedQueueRequestType]
    OfferTail: _ClassVar[NamedQueueRequestType]
    OfferHead: _ClassVar[NamedQueueRequestType]
    PollHead: _ClassVar[NamedQueueRequestType]
    PeekHead: _ClassVar[NamedQueueRequestType]
    PollTail: _ClassVar[NamedQueueRequestType]
    PeekTail: _ClassVar[NamedQueueRequestType]
    Size: _ClassVar[NamedQueueRequestType]
    ExtendedOfferTail: _ClassVar[NamedQueueRequestType]
    ExtendedOfferHead: _ClassVar[NamedQueueRequestType]

class NamedQueueResponseType(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    Message: _ClassVar[NamedQueueResponseType]
    QueueEvent: _ClassVar[NamedQueueResponseType]
    Destroyed: _ClassVar[NamedQueueResponseType]
    Truncated: _ClassVar[NamedQueueResponseType]

class NamedQueueType(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    Queue: _ClassVar[NamedQueueType]
    Deque: _ClassVar[NamedQueueType]
    PagedQueue: _ClassVar[NamedQueueType]
Unknown: NamedQueueRequestType
Clear: NamedQueueRequestType
Destroy: NamedQueueRequestType
EnsureQueue: NamedQueueRequestType
IsEmpty: NamedQueueRequestType
IsReady: NamedQueueRequestType
OfferTail: NamedQueueRequestType
OfferHead: NamedQueueRequestType
PollHead: NamedQueueRequestType
PeekHead: NamedQueueRequestType
PollTail: NamedQueueRequestType
PeekTail: NamedQueueRequestType
Size: NamedQueueRequestType
ExtendedOfferTail: NamedQueueRequestType
ExtendedOfferHead: NamedQueueRequestType
Message: NamedQueueResponseType
QueueEvent: NamedQueueResponseType
Destroyed: NamedQueueResponseType
Truncated: NamedQueueResponseType
Queue: NamedQueueType
Deque: NamedQueueType
PagedQueue: NamedQueueType

class NamedQueueRequest(_message.Message):
    __slots__ = ("type", "queueId", "message")
    TYPE_FIELD_NUMBER: _ClassVar[int]
    QUEUEID_FIELD_NUMBER: _ClassVar[int]
    MESSAGE_FIELD_NUMBER: _ClassVar[int]
    type: NamedQueueRequestType
    queueId: int
    message: _any_pb2.Any
    def __init__(self, type: _Optional[_Union[NamedQueueRequestType, str]] = ..., queueId: _Optional[int] = ..., message: _Optional[_Union[_any_pb2.Any, _Mapping]] = ...) -> None: ...

class NamedQueueResponse(_message.Message):
    __slots__ = ("queueId", "type", "message")
    QUEUEID_FIELD_NUMBER: _ClassVar[int]
    TYPE_FIELD_NUMBER: _ClassVar[int]
    MESSAGE_FIELD_NUMBER: _ClassVar[int]
    queueId: int
    type: NamedQueueResponseType
    message: _any_pb2.Any
    def __init__(self, queueId: _Optional[int] = ..., type: _Optional[_Union[NamedQueueResponseType, str]] = ..., message: _Optional[_Union[_any_pb2.Any, _Mapping]] = ...) -> None: ...

class EnsureQueueRequest(_message.Message):
    __slots__ = ("queue", "type")
    QUEUE_FIELD_NUMBER: _ClassVar[int]
    TYPE_FIELD_NUMBER: _ClassVar[int]
    queue: str
    type: NamedQueueType
    def __init__(self, queue: _Optional[str] = ..., type: _Optional[_Union[NamedQueueType, str]] = ...) -> None: ...

class QueueOfferResult(_message.Message):
    __slots__ = ("succeeded", "index")
    SUCCEEDED_FIELD_NUMBER: _ClassVar[int]
    INDEX_FIELD_NUMBER: _ClassVar[int]
    succeeded: bool
    index: int
    def __init__(self, succeeded: _Optional[bool] = ..., index: _Optional[int] = ...) -> None: ...

class OfferRequest(_message.Message):
    __slots__ = ("value", "ttl")
    VALUE_FIELD_NUMBER: _ClassVar[int]
    TTL_FIELD_NUMBER: _ClassVar[int]
    value: bytes
    ttl: int
    def __init__(self, value: _Optional[bytes] = ..., ttl: _Optional[int] = ...) -> None: ...
