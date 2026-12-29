import datetime

import coherence.common_messages_v1_pb2 as _common_messages_v1_pb2
from google.protobuf import any_pb2 as _any_pb2
from google.protobuf import empty_pb2 as _empty_pb2
from google.protobuf import timestamp_pb2 as _timestamp_pb2
from google.protobuf import wrappers_pb2 as _wrappers_pb2
from google.protobuf.internal import containers as _containers
from google.protobuf.internal import enum_type_wrapper as _enum_type_wrapper
from google.protobuf import descriptor as _descriptor
from google.protobuf import message as _message
from collections.abc import Iterable as _Iterable, Mapping as _Mapping
from typing import ClassVar as _ClassVar, Optional as _Optional, Union as _Union

DESCRIPTOR: _descriptor.FileDescriptor

class TopicServiceRequestType(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    RequestUnknown: _ClassVar[TopicServiceRequestType]
    EnsureTopic: _ClassVar[TopicServiceRequestType]
    DestroyTopic: _ClassVar[TopicServiceRequestType]
    GetChannelCount: _ClassVar[TopicServiceRequestType]
    GetSubscriberGroups: _ClassVar[TopicServiceRequestType]
    EnsureChannelCount: _ClassVar[TopicServiceRequestType]
    EnsureSubscriberGroup: _ClassVar[TopicServiceRequestType]
    DestroySubscriberGroup: _ClassVar[TopicServiceRequestType]
    GetRemainingMessages: _ClassVar[TopicServiceRequestType]
    GetTails: _ClassVar[TopicServiceRequestType]
    EnsurePublisher: _ClassVar[TopicServiceRequestType]
    DestroyPublisher: _ClassVar[TopicServiceRequestType]
    Publish: _ClassVar[TopicServiceRequestType]
    EnsureSubscriber: _ClassVar[TopicServiceRequestType]
    DestroySubscriber: _ClassVar[TopicServiceRequestType]
    InitializeSubscription: _ClassVar[TopicServiceRequestType]
    EnsureSubscription: _ClassVar[TopicServiceRequestType]
    GetSubscriberHeads: _ClassVar[TopicServiceRequestType]
    GetLastCommited: _ClassVar[TopicServiceRequestType]
    GetOwnedChannels: _ClassVar[TopicServiceRequestType]
    SubscriberHeartbeat: _ClassVar[TopicServiceRequestType]
    IsPositionCommitted: _ClassVar[TopicServiceRequestType]
    PeekAtPosition: _ClassVar[TopicServiceRequestType]
    Receive: _ClassVar[TopicServiceRequestType]
    SeekSubscriber: _ClassVar[TopicServiceRequestType]
    CommitPosition: _ClassVar[TopicServiceRequestType]
    EnsureSimpleSubscriber: _ClassVar[TopicServiceRequestType]
    SimpleReceive: _ClassVar[TopicServiceRequestType]

class ResponseType(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    Message: _ClassVar[ResponseType]
    Event: _ClassVar[ResponseType]

class TopicEventType(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    EventUnknown: _ClassVar[TopicEventType]
    TopicDestroyed: _ClassVar[TopicEventType]

class PublisherEventType(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    PublisherEventUnknown: _ClassVar[PublisherEventType]
    PublisherConnected: _ClassVar[PublisherEventType]
    PublisherDisconnected: _ClassVar[PublisherEventType]
    PublisherChannelsFreed: _ClassVar[PublisherEventType]
    PublisherDestroyed: _ClassVar[PublisherEventType]
    PublisherReleased: _ClassVar[PublisherEventType]

class PublishStatus(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    Success: _ClassVar[PublishStatus]
    TopicFull: _ClassVar[PublishStatus]

class SubscriberEventType(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    SubscriberEventUnknown: _ClassVar[SubscriberEventType]
    SubscriberGroupDestroyed: _ClassVar[SubscriberEventType]
    SubscriberChannelAllocation: _ClassVar[SubscriberEventType]
    SubscriberChannelsLost: _ClassVar[SubscriberEventType]
    SubscriberChannelPopulated: _ClassVar[SubscriberEventType]
    SubscriberChannelHead: _ClassVar[SubscriberEventType]
    SubscriberUnsubscribed: _ClassVar[SubscriberEventType]
    SubscriberDestroyed: _ClassVar[SubscriberEventType]
    SubscriberReleased: _ClassVar[SubscriberEventType]
    SubscriberDisconnected: _ClassVar[SubscriberEventType]

class ReceiveStatus(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    ReceiveSuccess: _ClassVar[ReceiveStatus]
    ChannelExhausted: _ClassVar[ReceiveStatus]
    ChannelNotAllocatedChannel: _ClassVar[ReceiveStatus]
    UnknownSubscriber: _ClassVar[ReceiveStatus]

class CommitResponseStatus(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
    __slots__ = ()
    Committed: _ClassVar[CommitResponseStatus]
    AlreadyCommitted: _ClassVar[CommitResponseStatus]
    Rejected: _ClassVar[CommitResponseStatus]
    Unowned: _ClassVar[CommitResponseStatus]
    NothingToCommit: _ClassVar[CommitResponseStatus]
RequestUnknown: TopicServiceRequestType
EnsureTopic: TopicServiceRequestType
DestroyTopic: TopicServiceRequestType
GetChannelCount: TopicServiceRequestType
GetSubscriberGroups: TopicServiceRequestType
EnsureChannelCount: TopicServiceRequestType
EnsureSubscriberGroup: TopicServiceRequestType
DestroySubscriberGroup: TopicServiceRequestType
GetRemainingMessages: TopicServiceRequestType
GetTails: TopicServiceRequestType
EnsurePublisher: TopicServiceRequestType
DestroyPublisher: TopicServiceRequestType
Publish: TopicServiceRequestType
EnsureSubscriber: TopicServiceRequestType
DestroySubscriber: TopicServiceRequestType
InitializeSubscription: TopicServiceRequestType
EnsureSubscription: TopicServiceRequestType
GetSubscriberHeads: TopicServiceRequestType
GetLastCommited: TopicServiceRequestType
GetOwnedChannels: TopicServiceRequestType
SubscriberHeartbeat: TopicServiceRequestType
IsPositionCommitted: TopicServiceRequestType
PeekAtPosition: TopicServiceRequestType
Receive: TopicServiceRequestType
SeekSubscriber: TopicServiceRequestType
CommitPosition: TopicServiceRequestType
EnsureSimpleSubscriber: TopicServiceRequestType
SimpleReceive: TopicServiceRequestType
Message: ResponseType
Event: ResponseType
EventUnknown: TopicEventType
TopicDestroyed: TopicEventType
PublisherEventUnknown: PublisherEventType
PublisherConnected: PublisherEventType
PublisherDisconnected: PublisherEventType
PublisherChannelsFreed: PublisherEventType
PublisherDestroyed: PublisherEventType
PublisherReleased: PublisherEventType
Success: PublishStatus
TopicFull: PublishStatus
SubscriberEventUnknown: SubscriberEventType
SubscriberGroupDestroyed: SubscriberEventType
SubscriberChannelAllocation: SubscriberEventType
SubscriberChannelsLost: SubscriberEventType
SubscriberChannelPopulated: SubscriberEventType
SubscriberChannelHead: SubscriberEventType
SubscriberUnsubscribed: SubscriberEventType
SubscriberDestroyed: SubscriberEventType
SubscriberReleased: SubscriberEventType
SubscriberDisconnected: SubscriberEventType
ReceiveSuccess: ReceiveStatus
ChannelExhausted: ReceiveStatus
ChannelNotAllocatedChannel: ReceiveStatus
UnknownSubscriber: ReceiveStatus
Committed: CommitResponseStatus
AlreadyCommitted: CommitResponseStatus
Rejected: CommitResponseStatus
Unowned: CommitResponseStatus
NothingToCommit: CommitResponseStatus

class TopicServiceRequest(_message.Message):
    __slots__ = ("type", "proxyId", "message")
    TYPE_FIELD_NUMBER: _ClassVar[int]
    PROXYID_FIELD_NUMBER: _ClassVar[int]
    MESSAGE_FIELD_NUMBER: _ClassVar[int]
    type: TopicServiceRequestType
    proxyId: int
    message: _any_pb2.Any
    def __init__(self, type: _Optional[_Union[TopicServiceRequestType, str]] = ..., proxyId: _Optional[int] = ..., message: _Optional[_Union[_any_pb2.Any, _Mapping]] = ...) -> None: ...

class TopicServiceResponse(_message.Message):
    __slots__ = ("proxyId", "type", "message")
    PROXYID_FIELD_NUMBER: _ClassVar[int]
    TYPE_FIELD_NUMBER: _ClassVar[int]
    MESSAGE_FIELD_NUMBER: _ClassVar[int]
    proxyId: int
    type: ResponseType
    message: _any_pb2.Any
    def __init__(self, proxyId: _Optional[int] = ..., type: _Optional[_Union[ResponseType, str]] = ..., message: _Optional[_Union[_any_pb2.Any, _Mapping]] = ...) -> None: ...

class EnsureTopicRequest(_message.Message):
    __slots__ = ("topic",)
    TOPIC_FIELD_NUMBER: _ClassVar[int]
    topic: str
    def __init__(self, topic: _Optional[str] = ...) -> None: ...

class NamedTopicEvent(_message.Message):
    __slots__ = ("type",)
    TYPE_FIELD_NUMBER: _ClassVar[int]
    type: TopicEventType
    def __init__(self, type: _Optional[_Union[TopicEventType, str]] = ...) -> None: ...

class EnsureChannelCountRequest(_message.Message):
    __slots__ = ("topic", "requiredCount", "channelCount")
    TOPIC_FIELD_NUMBER: _ClassVar[int]
    REQUIREDCOUNT_FIELD_NUMBER: _ClassVar[int]
    CHANNELCOUNT_FIELD_NUMBER: _ClassVar[int]
    topic: str
    requiredCount: int
    channelCount: int
    def __init__(self, topic: _Optional[str] = ..., requiredCount: _Optional[int] = ..., channelCount: _Optional[int] = ...) -> None: ...

class EnsureSubscriberGroupRequest(_message.Message):
    __slots__ = ("subscriberGroup", "filter", "extractor")
    SUBSCRIBERGROUP_FIELD_NUMBER: _ClassVar[int]
    FILTER_FIELD_NUMBER: _ClassVar[int]
    EXTRACTOR_FIELD_NUMBER: _ClassVar[int]
    subscriberGroup: str
    filter: bytes
    extractor: bytes
    def __init__(self, subscriberGroup: _Optional[str] = ..., filter: _Optional[bytes] = ..., extractor: _Optional[bytes] = ...) -> None: ...

class GetRemainingMessagesRequest(_message.Message):
    __slots__ = ("topic", "subscriberGroup", "channels")
    TOPIC_FIELD_NUMBER: _ClassVar[int]
    SUBSCRIBERGROUP_FIELD_NUMBER: _ClassVar[int]
    CHANNELS_FIELD_NUMBER: _ClassVar[int]
    topic: str
    subscriberGroup: str
    channels: _containers.RepeatedScalarFieldContainer[int]
    def __init__(self, topic: _Optional[str] = ..., subscriberGroup: _Optional[str] = ..., channels: _Optional[_Iterable[int]] = ...) -> None: ...

class EnsurePublisherRequest(_message.Message):
    __slots__ = ("topic", "channelCount")
    TOPIC_FIELD_NUMBER: _ClassVar[int]
    CHANNELCOUNT_FIELD_NUMBER: _ClassVar[int]
    topic: str
    channelCount: int
    def __init__(self, topic: _Optional[str] = ..., channelCount: _Optional[int] = ...) -> None: ...

class EnsurePublisherResponse(_message.Message):
    __slots__ = ("proxyId", "publisherId", "channelCount", "maxBatchSize")
    PROXYID_FIELD_NUMBER: _ClassVar[int]
    PUBLISHERID_FIELD_NUMBER: _ClassVar[int]
    CHANNELCOUNT_FIELD_NUMBER: _ClassVar[int]
    MAXBATCHSIZE_FIELD_NUMBER: _ClassVar[int]
    proxyId: int
    publisherId: int
    channelCount: int
    maxBatchSize: int
    def __init__(self, proxyId: _Optional[int] = ..., publisherId: _Optional[int] = ..., channelCount: _Optional[int] = ..., maxBatchSize: _Optional[int] = ...) -> None: ...

class PublisherEvent(_message.Message):
    __slots__ = ("type", "channels")
    TYPE_FIELD_NUMBER: _ClassVar[int]
    CHANNELS_FIELD_NUMBER: _ClassVar[int]
    type: PublisherEventType
    channels: _containers.RepeatedScalarFieldContainer[int]
    def __init__(self, type: _Optional[_Union[PublisherEventType, str]] = ..., channels: _Optional[_Iterable[int]] = ...) -> None: ...

class PublishRequest(_message.Message):
    __slots__ = ("channel", "values", "notificationIdentifier")
    CHANNEL_FIELD_NUMBER: _ClassVar[int]
    VALUES_FIELD_NUMBER: _ClassVar[int]
    NOTIFICATIONIDENTIFIER_FIELD_NUMBER: _ClassVar[int]
    channel: int
    values: _containers.RepeatedScalarFieldContainer[bytes]
    notificationIdentifier: int
    def __init__(self, channel: _Optional[int] = ..., values: _Optional[_Iterable[bytes]] = ..., notificationIdentifier: _Optional[int] = ...) -> None: ...

class PublishedValueStatus(_message.Message):
    __slots__ = ("position", "error")
    POSITION_FIELD_NUMBER: _ClassVar[int]
    ERROR_FIELD_NUMBER: _ClassVar[int]
    position: TopicPosition
    error: _common_messages_v1_pb2.ErrorMessage
    def __init__(self, position: _Optional[_Union[TopicPosition, _Mapping]] = ..., error: _Optional[_Union[_common_messages_v1_pb2.ErrorMessage, _Mapping]] = ...) -> None: ...

class PublishResult(_message.Message):
    __slots__ = ("channel", "status", "acceptedCount", "remainingCapacity", "valueStatus")
    CHANNEL_FIELD_NUMBER: _ClassVar[int]
    STATUS_FIELD_NUMBER: _ClassVar[int]
    ACCEPTEDCOUNT_FIELD_NUMBER: _ClassVar[int]
    REMAININGCAPACITY_FIELD_NUMBER: _ClassVar[int]
    VALUESTATUS_FIELD_NUMBER: _ClassVar[int]
    channel: int
    status: PublishStatus
    acceptedCount: int
    remainingCapacity: int
    valueStatus: _containers.RepeatedCompositeFieldContainer[PublishedValueStatus]
    def __init__(self, channel: _Optional[int] = ..., status: _Optional[_Union[PublishStatus, str]] = ..., acceptedCount: _Optional[int] = ..., remainingCapacity: _Optional[int] = ..., valueStatus: _Optional[_Iterable[_Union[PublishedValueStatus, _Mapping]]] = ...) -> None: ...

class PagedPosition(_message.Message):
    __slots__ = ("page", "offset")
    PAGE_FIELD_NUMBER: _ClassVar[int]
    OFFSET_FIELD_NUMBER: _ClassVar[int]
    page: int
    offset: int
    def __init__(self, page: _Optional[int] = ..., offset: _Optional[int] = ...) -> None: ...

class TopicPosition(_message.Message):
    __slots__ = ("position",)
    POSITION_FIELD_NUMBER: _ClassVar[int]
    position: _any_pb2.Any
    def __init__(self, position: _Optional[_Union[_any_pb2.Any, _Mapping]] = ...) -> None: ...

class EnsureSubscriberResponse(_message.Message):
    __slots__ = ("proxyId", "subscriberId", "groupId")
    PROXYID_FIELD_NUMBER: _ClassVar[int]
    SUBSCRIBERID_FIELD_NUMBER: _ClassVar[int]
    GROUPID_FIELD_NUMBER: _ClassVar[int]
    proxyId: int
    subscriberId: SubscriberId
    groupId: SubscriberGroupId
    def __init__(self, proxyId: _Optional[int] = ..., subscriberId: _Optional[_Union[SubscriberId, _Mapping]] = ..., groupId: _Optional[_Union[SubscriberGroupId, _Mapping]] = ...) -> None: ...

class EnsureSubscriberRequest(_message.Message):
    __slots__ = ("topic", "subscriberGroup", "filter", "extractor", "completeOnEmpty", "channels")
    TOPIC_FIELD_NUMBER: _ClassVar[int]
    SUBSCRIBERGROUP_FIELD_NUMBER: _ClassVar[int]
    FILTER_FIELD_NUMBER: _ClassVar[int]
    EXTRACTOR_FIELD_NUMBER: _ClassVar[int]
    COMPLETEONEMPTY_FIELD_NUMBER: _ClassVar[int]
    CHANNELS_FIELD_NUMBER: _ClassVar[int]
    topic: str
    subscriberGroup: str
    filter: bytes
    extractor: bytes
    completeOnEmpty: bool
    channels: _containers.RepeatedScalarFieldContainer[int]
    def __init__(self, topic: _Optional[str] = ..., subscriberGroup: _Optional[str] = ..., filter: _Optional[bytes] = ..., extractor: _Optional[bytes] = ..., completeOnEmpty: _Optional[bool] = ..., channels: _Optional[_Iterable[int]] = ...) -> None: ...

class EnsureSimpleSubscriberRequest(_message.Message):
    __slots__ = ("topic", "subscriberGroup", "filter", "extractor", "completeOnEmpty", "channels")
    TOPIC_FIELD_NUMBER: _ClassVar[int]
    SUBSCRIBERGROUP_FIELD_NUMBER: _ClassVar[int]
    FILTER_FIELD_NUMBER: _ClassVar[int]
    EXTRACTOR_FIELD_NUMBER: _ClassVar[int]
    COMPLETEONEMPTY_FIELD_NUMBER: _ClassVar[int]
    CHANNELS_FIELD_NUMBER: _ClassVar[int]
    topic: str
    subscriberGroup: str
    filter: bytes
    extractor: bytes
    completeOnEmpty: bool
    channels: _containers.RepeatedScalarFieldContainer[int]
    def __init__(self, topic: _Optional[str] = ..., subscriberGroup: _Optional[str] = ..., filter: _Optional[bytes] = ..., extractor: _Optional[bytes] = ..., completeOnEmpty: _Optional[bool] = ..., channels: _Optional[_Iterable[int]] = ...) -> None: ...

class SubscriberEvent(_message.Message):
    __slots__ = ("type", "channels")
    TYPE_FIELD_NUMBER: _ClassVar[int]
    CHANNELS_FIELD_NUMBER: _ClassVar[int]
    type: SubscriberEventType
    channels: _containers.RepeatedScalarFieldContainer[int]
    def __init__(self, type: _Optional[_Union[SubscriberEventType, str]] = ..., channels: _Optional[_Iterable[int]] = ...) -> None: ...

class SubscriberId(_message.Message):
    __slots__ = ("id", "uuid")
    ID_FIELD_NUMBER: _ClassVar[int]
    UUID_FIELD_NUMBER: _ClassVar[int]
    id: int
    uuid: bytes
    def __init__(self, id: _Optional[int] = ..., uuid: _Optional[bytes] = ...) -> None: ...

class SubscriberGroupId(_message.Message):
    __slots__ = ("name", "id")
    NAME_FIELD_NUMBER: _ClassVar[int]
    ID_FIELD_NUMBER: _ClassVar[int]
    name: str
    id: int
    def __init__(self, name: _Optional[str] = ..., id: _Optional[int] = ...) -> None: ...

class InitializeSubscriptionRequest(_message.Message):
    __slots__ = ("disconnected", "reconnect", "forceReconnect")
    DISCONNECTED_FIELD_NUMBER: _ClassVar[int]
    RECONNECT_FIELD_NUMBER: _ClassVar[int]
    FORCERECONNECT_FIELD_NUMBER: _ClassVar[int]
    disconnected: bool
    reconnect: bool
    forceReconnect: bool
    def __init__(self, disconnected: _Optional[bool] = ..., reconnect: _Optional[bool] = ..., forceReconnect: _Optional[bool] = ...) -> None: ...

class InitializeSubscriptionResponse(_message.Message):
    __slots__ = ("subscriptionId", "timestamp", "heads")
    SUBSCRIPTIONID_FIELD_NUMBER: _ClassVar[int]
    TIMESTAMP_FIELD_NUMBER: _ClassVar[int]
    HEADS_FIELD_NUMBER: _ClassVar[int]
    subscriptionId: int
    timestamp: _timestamp_pb2.Timestamp
    heads: _containers.RepeatedCompositeFieldContainer[TopicPosition]
    def __init__(self, subscriptionId: _Optional[int] = ..., timestamp: _Optional[_Union[datetime.datetime, _timestamp_pb2.Timestamp, _Mapping]] = ..., heads: _Optional[_Iterable[_Union[TopicPosition, _Mapping]]] = ...) -> None: ...

class EnsureSubscriptionRequest(_message.Message):
    __slots__ = ("subscriptionId", "forceReconnect")
    SUBSCRIPTIONID_FIELD_NUMBER: _ClassVar[int]
    FORCERECONNECT_FIELD_NUMBER: _ClassVar[int]
    subscriptionId: int
    forceReconnect: bool
    def __init__(self, subscriptionId: _Optional[int] = ..., forceReconnect: _Optional[bool] = ...) -> None: ...

class TopicElement(_message.Message):
    __slots__ = ("channel", "value", "position", "timestamp")
    CHANNEL_FIELD_NUMBER: _ClassVar[int]
    VALUE_FIELD_NUMBER: _ClassVar[int]
    POSITION_FIELD_NUMBER: _ClassVar[int]
    TIMESTAMP_FIELD_NUMBER: _ClassVar[int]
    channel: int
    value: bytes
    position: TopicPosition
    timestamp: _timestamp_pb2.Timestamp
    def __init__(self, channel: _Optional[int] = ..., value: _Optional[bytes] = ..., position: _Optional[_Union[TopicPosition, _Mapping]] = ..., timestamp: _Optional[_Union[datetime.datetime, _timestamp_pb2.Timestamp, _Mapping]] = ...) -> None: ...

class ReceiveRequest(_message.Message):
    __slots__ = ("channel", "maxMessages")
    CHANNEL_FIELD_NUMBER: _ClassVar[int]
    MAXMESSAGES_FIELD_NUMBER: _ClassVar[int]
    channel: int
    maxMessages: int
    def __init__(self, channel: _Optional[int] = ..., maxMessages: _Optional[int] = ...) -> None: ...

class SimpleReceiveRequest(_message.Message):
    __slots__ = ("maxMessages",)
    MAXMESSAGES_FIELD_NUMBER: _ClassVar[int]
    maxMessages: int
    def __init__(self, maxMessages: _Optional[int] = ...) -> None: ...

class ReceiveResponse(_message.Message):
    __slots__ = ("status", "values", "headPosition", "remainingValues")
    STATUS_FIELD_NUMBER: _ClassVar[int]
    VALUES_FIELD_NUMBER: _ClassVar[int]
    HEADPOSITION_FIELD_NUMBER: _ClassVar[int]
    REMAININGVALUES_FIELD_NUMBER: _ClassVar[int]
    status: ReceiveStatus
    values: _containers.RepeatedScalarFieldContainer[bytes]
    headPosition: TopicPosition
    remainingValues: int
    def __init__(self, status: _Optional[_Union[ReceiveStatus, str]] = ..., values: _Optional[_Iterable[bytes]] = ..., headPosition: _Optional[_Union[TopicPosition, _Mapping]] = ..., remainingValues: _Optional[int] = ...) -> None: ...

class SimpleReceiveResponse(_message.Message):
    __slots__ = ("status", "values")
    STATUS_FIELD_NUMBER: _ClassVar[int]
    VALUES_FIELD_NUMBER: _ClassVar[int]
    status: ReceiveStatus
    values: _containers.RepeatedCompositeFieldContainer[TopicElement]
    def __init__(self, status: _Optional[_Union[ReceiveStatus, str]] = ..., values: _Optional[_Iterable[_Union[TopicElement, _Mapping]]] = ...) -> None: ...

class SeekRequest(_message.Message):
    __slots__ = ("byPosition", "byTimestamp")
    BYPOSITION_FIELD_NUMBER: _ClassVar[int]
    BYTIMESTAMP_FIELD_NUMBER: _ClassVar[int]
    byPosition: MapOfChannelAndPosition
    byTimestamp: MapOfChannelAndTimestamp
    def __init__(self, byPosition: _Optional[_Union[MapOfChannelAndPosition, _Mapping]] = ..., byTimestamp: _Optional[_Union[MapOfChannelAndTimestamp, _Mapping]] = ...) -> None: ...

class SeekedPositions(_message.Message):
    __slots__ = ("head", "seekedTo")
    HEAD_FIELD_NUMBER: _ClassVar[int]
    SEEKEDTO_FIELD_NUMBER: _ClassVar[int]
    head: TopicPosition
    seekedTo: TopicPosition
    def __init__(self, head: _Optional[_Union[TopicPosition, _Mapping]] = ..., seekedTo: _Optional[_Union[TopicPosition, _Mapping]] = ...) -> None: ...

class SeekResponse(_message.Message):
    __slots__ = ("positions",)
    class PositionsEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: int
        value: SeekedPositions
        def __init__(self, key: _Optional[int] = ..., value: _Optional[_Union[SeekedPositions, _Mapping]] = ...) -> None: ...
    POSITIONS_FIELD_NUMBER: _ClassVar[int]
    positions: _containers.MessageMap[int, SeekedPositions]
    def __init__(self, positions: _Optional[_Mapping[int, SeekedPositions]] = ...) -> None: ...

class CommitResponse(_message.Message):
    __slots__ = ("channel", "position", "head", "status", "error")
    CHANNEL_FIELD_NUMBER: _ClassVar[int]
    POSITION_FIELD_NUMBER: _ClassVar[int]
    HEAD_FIELD_NUMBER: _ClassVar[int]
    STATUS_FIELD_NUMBER: _ClassVar[int]
    ERROR_FIELD_NUMBER: _ClassVar[int]
    channel: int
    position: TopicPosition
    head: TopicPosition
    status: CommitResponseStatus
    error: _common_messages_v1_pb2.ErrorMessage
    def __init__(self, channel: _Optional[int] = ..., position: _Optional[_Union[TopicPosition, _Mapping]] = ..., head: _Optional[_Union[TopicPosition, _Mapping]] = ..., status: _Optional[_Union[CommitResponseStatus, str]] = ..., error: _Optional[_Union[_common_messages_v1_pb2.ErrorMessage, _Mapping]] = ...) -> None: ...

class ChannelAndPosition(_message.Message):
    __slots__ = ("channel", "position")
    CHANNEL_FIELD_NUMBER: _ClassVar[int]
    POSITION_FIELD_NUMBER: _ClassVar[int]
    channel: int
    position: TopicPosition
    def __init__(self, channel: _Optional[int] = ..., position: _Optional[_Union[TopicPosition, _Mapping]] = ...) -> None: ...

class MapOfChannelAndPosition(_message.Message):
    __slots__ = ("positions",)
    class PositionsEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: int
        value: TopicPosition
        def __init__(self, key: _Optional[int] = ..., value: _Optional[_Union[TopicPosition, _Mapping]] = ...) -> None: ...
    POSITIONS_FIELD_NUMBER: _ClassVar[int]
    positions: _containers.MessageMap[int, TopicPosition]
    def __init__(self, positions: _Optional[_Mapping[int, TopicPosition]] = ...) -> None: ...

class MapOfChannelAndTimestamp(_message.Message):
    __slots__ = ("timestamps",)
    class TimestampsEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: int
        value: _timestamp_pb2.Timestamp
        def __init__(self, key: _Optional[int] = ..., value: _Optional[_Union[datetime.datetime, _timestamp_pb2.Timestamp, _Mapping]] = ...) -> None: ...
    TIMESTAMPS_FIELD_NUMBER: _ClassVar[int]
    timestamps: _containers.MessageMap[int, _timestamp_pb2.Timestamp]
    def __init__(self, timestamps: _Optional[_Mapping[int, _timestamp_pb2.Timestamp]] = ...) -> None: ...
