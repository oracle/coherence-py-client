# Copyright (c) 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""TopicService 1 and NamedTopic 1 controls. Only PageElement values use application POF."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from . import _pof as pof
from ._extend_wire import ProtocolError, Response
from .pof import PofFrame
from .topic import CommitResult, CommitStatus, PublishResult, PublishStatus, TopicPosition

TOPIC, PUBLISHER, SUBSCRIBER = 5, 8, 12
LIMIT = 65536
Fields = tuple[tuple[int, object], ...]


def _integer(r: Response) -> int:
    tag = r.packed()
    if tag == pof._INT32:
        return r.packed()
    if -64 <= tag <= -41:
        return -42 - tag
    raise ProtocolError("Expected topic integer")


def count(r: Response) -> int:
    n = _integer(r)
    if n < 0:
        raise ProtocolError("Negative topic count")
    return n


def channel_count(r: Response) -> int:
    n = count(r)
    if not n:
        raise ProtocolError("Missing topic channels")
    return n


def _size(r: Response, limit: int = LIMIT) -> int:
    n = r.count()
    if n > limit:
        raise ProtocolError("Topic collection exceeds limit")
    return n


def _string(r: Response) -> str:
    r.expect(pof._STRING)
    return r.take(r.packed()).decode("utf-8")


def _enum(r: Response, type_id: int) -> str:
    r.expect(type_id, 0, 0)
    name = _string(r)
    r.expect(-1)
    return name


def _group(r: Response) -> str | None:
    r.expect(560, 0, 0)
    name = _string(r)
    i = r.packed()
    if i == 1:
        r.expect(pof._INT64)
        if r.packed(64) <= 0:
            raise ProtocolError("Invalid anonymous group")
        r.expect(-1)
        return None
    if i != -1 or not name.strip():
        raise ProtocolError("Invalid subscriber group")
    return name


def groups(r: Response) -> frozenset[str]:
    r.expect(pof._COLLECTION)
    result: set[str] = set()
    for _ in range(_size(r)):
        group = _group(r)
        if group is None or group in result:
            raise ProtocolError("Invalid durable group list")
        result.add(group)
    return frozenset(result)


def _uri(r: Response) -> int:
    match = re.fullmatch(r"channel:([1-9]\d{0,9})#NamedTopicProtocol", _string(r), re.ASCII)
    if match is None or int(match[1]) > 0x7FFFFFFF:
        raise ProtocolError("Invalid NamedTopic channel URI")
    return int(match[1])


@dataclass(frozen=True)
class Opened:
    channel: int
    channels: int = 0
    batch_bytes: int = 0


def opened(r: Response, kind: int, group: str | None) -> Opened:
    if kind == TOPIC:
        return Opened(_uri(r))
    if kind == PUBLISHER:
        r.expect(pof._ARRAY, 4)
        channel = _uri(r)
        r.expect(pof._INT64)
        r.packed(64)  # publisher ID
        r.expect(pof._INT64)
        size = r.packed(64)
        if size <= 0:
            raise ProtocolError("Invalid publisher byte budget")
        return Opened(channel, channel_count(r), size)
    r.expect(pof._ARRAY, 3)
    channel = _uri(r)
    r.expect(599, 0, 0)
    notification = _integer(r)
    r.expect(1)
    member = channel_count(r)
    r.expect(2)
    r.uuid()
    r.expect(3, pof._INT64)
    if r.packed(64) != (member << 32 | notification & 0xFFFFFFFF):
        raise ProtocolError("Invalid subscriber identifier")
    r.expect(-1)
    if _group(r) != group:
        raise ProtocolError("Unexpected subscriber group")
    return Opened(channel)


def _position(r: Response) -> TopicPosition:
    r.expect(580, 0)
    page = offset = 0
    i = r.packed()
    if i == 0:
        r.expect(pof._INT64)
        page = r.packed(64)
        i = r.packed()
    if i == 1:
        offset = _integer(r)
        i = r.packed()
    if i != -1:
        raise ProtocolError("Invalid paged position")
    return TopicPosition(page, offset)


def position_fields(channel: int, position: TopicPosition) -> Fields:
    if (
        not isinstance(position, TopicPosition)
        or type(position.page) is not int
        or type(position.offset) is not int
        or not 0 <= position.page < 1 << 63
        or not 0 <= position.offset < 1 << 31
    ):
        raise ValueError("Expected a non-negative paged topic position")
    value = pof.UserType(580, 0, ((0, pof.Int64(position.page)), (1, pof.Int32(position.offset))))
    return ((10, pof.Int32(channel)), (11, value))


def last_committed(r: Response) -> dict[int, TopicPosition]:
    r.expect(pof._MAP)
    result: dict[int, TopicPosition] = {}
    for _ in range(_size(r)):
        channel = count(r)
        if channel in result:
            raise ProtocolError("Duplicate commit channel")
        result[channel] = _position(r)
    return result


def _statuses(r: Response, channel: int, accepted: int) -> tuple[PublishStatus, ...]:
    r.expect(pof._SPARSE_ARRAY, accepted)
    statuses = []
    last = (-1, -1)
    for index in range(accepted):
        r.expect(index, 540, 0, 0)
        if count(r) != channel:
            raise ProtocolError("Publish status on another channel")
        r.expect(1)
        pos = _position(r)
        if min(pos.page, pos.offset) < 0 or (pos.page, pos.offset) <= last:
            raise ProtocolError("Invalid publication order")
        last = pos.page, pos.offset
        statuses.append(PublishStatus(pos, None))
        r.expect(-1)
    r.expect(-1)
    return tuple(statuses)


def _retry_cookie(r: Response) -> None:
    # Validate the cookie without acting on a request to resubmit.
    tag = r.packed()
    if tag == pof._INT64:
        r.packed(64)
    elif tag != pof._NULL:
        raise ProtocolError("Invalid retry cookie")


def published(r: Response, channel: int, submitted: int) -> PublishResult:
    r.expect(542, 0, 0)
    if count(r) != channel:
        raise ProtocolError("Wrong publish channel")
    accepted = remaining = 0
    statuses: tuple[PublishStatus, ...] = ()
    i = r.packed()
    if i == 1:
        accepted = count(r)
        if accepted > submitted:
            raise ProtocolError("Too many published elements")
        i = r.packed()
    if i == 2:
        statuses = _statuses(r, channel, accepted)
        i = r.packed()
    if i == 4:
        remaining = _integer(r)
        i = r.packed()
    if i == 5:
        _retry_cookie(r)
        i = r.packed()
    if i != 6 or len(statuses) != accepted:
        raise ProtocolError("Incomplete publish acknowledgement")
    status = _enum(r, 541)
    r.expect(-1)
    if status == "Retry" and accepted == submitted:
        raise ProtocolError("Retry contradicts complete publication")
    if status not in ("Success", "TopicFull", "Retry") or (status == "Success" and accepted != submitted):
        raise ProtocolError("Invalid publish result")
    return PublishResult(channel, submitted, accepted, remaining, status == "TopicFull", statuses)


@dataclass(frozen=True)
class Delivery:
    channel: int
    position: TopicPosition
    timestamp: datetime
    value: bytes


def _element(r: Response) -> Delivery:
    # FMT_BIN_DECO, value and DECO_RSVD_1. Four packed numbers in the decoration.
    decorated = Response(r.take(r.packed()))
    if decorated.take(2) != b"\x12\x41":
        raise ProtocolError("Missing page element metadata")
    value = PofFrame(decorated.take(decorated.packed())).data
    meta = Response(decorated.take(decorated.packed()))
    channel, page, offset, millis = meta.packed(), meta.packed(64), meta.packed(), meta.packed(64)
    if min(channel, page, offset, millis) < 0 or meta.pos != len(meta.data) or decorated.pos != len(decorated.data):
        raise ProtocolError("Invalid page element")
    timestamp = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(milliseconds=millis)
    return Delivery(channel, TopicPosition(page, offset), timestamp, value)


def received(r: Response, limit: int) -> list[Delivery]:
    r.expect(546, 0, 0, pof._UNIFORM_COLLECTION, pof._BINARY)
    rows = []
    last: dict[int, tuple[int, int]] = {}
    for _ in range(_size(r, limit)):
        item = _element(r)
        index = (item.position.page, item.position.offset)
        if index <= last.get(item.channel, (-1, -1)):
            raise ProtocolError("Invalid delivery order")
        last[item.channel] = index
        rows.append(item)
    r.expect(2)
    if _enum(r, 545) != "Success":
        raise ProtocolError("Unsuccessful receive")
    r.expect(3)
    if _position(r) != TopicPosition(-1, 0x7FFFFFFF):
        raise ProtocolError("Unexpected simple subscriber head")
    r.expect(-1)
    return rows


_COMMIT = {
    "Committed": CommitStatus.COMMITTED,
    "AlreadyCommitted": CommitStatus.ALREADY_COMMITTED,
    "Unowned": CommitStatus.UNOWNED,
    "Rejected": CommitStatus.REJECTED,
    "NothingToCommit": CommitStatus.NOTHING_TO_COMMIT,
}


def committed(r: Response, channel: int, pos: TopicPosition) -> CommitResult:
    r.expect(pof._ARRAY, 2, 582, 1, 0)
    if count(r) != channel:
        raise ProtocolError("Wrong commit channel")
    r.expect(1)
    if _position(r) != pos:
        raise ProtocolError("Wrong commit position")
    r.expect(2)
    status = _COMMIT.get(_enum(r, 583))
    if status is None:
        raise ProtocolError("Unknown commit status")
    r.expect(3)
    error = r.packed()
    if status == CommitStatus.REJECTED and error == 0:
        # Only consume a bounded, cause-free PortableException.
        r.expect(0, 0)
        _string(r)
        r.expect(1)
        _string(r)
        r.expect(2, pof._UNIFORM_COLLECTION, pof._STRING)
        for _ in range(_size(r, 1024)):
            r.take(r.packed())
        r.expect(3, pof._NULL, -1)
    elif error != pof._NULL:
        raise ProtocolError("Invalid commit exception")
    r.expect(-1)
    return CommitResult(status, channel, pos, _position(r), "Commit rejected" if error == 0 else None)


def _channels(r: Response, uniform: bool) -> frozenset[int]:
    result = set()
    last = -1
    for _ in range(_size(r)):
        ch = r.packed() if uniform else count(r)
        if ch <= last:
            raise ProtocolError("Invalid channel list")
        result.add(ch)
        last = ch
    return frozenset(result)


def owned(r: Response) -> frozenset[int]:
    r.expect(pof._COLLECTION)
    return _channels(r, False)


def subscriber_event(r: Response) -> tuple[int, frozenset[int]]:
    ordinal = 0  # GroupDestroyed can omit its zero ordinal.
    assigned: frozenset[int] = frozenset()
    for i, _ in r.property_indexes():
        if i == 10:
            ordinal = count(r)
        elif i == 11:
            r.expect(pof._UNIFORM_ARRAY, pof._INT32)
            _channels(r, True)
        elif i == 12:
            r.expect(pof._UNIFORM_COLLECTION, pof._INT32)
            assigned = _channels(r, True)
        else:
            raise ProtocolError("Unknown subscriber event property")
    if ordinal > 8:
        raise ProtocolError("Unknown subscriber event")
    return ordinal, assigned


def publisher_event(r: Response) -> bool:
    r.expect(10)
    event = _enum(r, 547)
    if r.pos + 1 < len(r.data):
        r.expect(20, pof._UNIFORM_ARRAY, pof._INT32)
        _channels(r, True)
    r.expect(-1)
    if event in ("Connected", "ChannelsFreed"):
        return False
    if event in ("Destroyed", "Released", "Disconnected"):
        return True
    raise ProtocolError("Unknown publisher event")


def destroyed(r: Response, name: str) -> None:
    r.expect(0)
    tag = r.packed()
    if tag == pof._STRING:
        r.take(r.packed())
    elif tag != pof._NULL:
        raise ProtocolError("Invalid topic destruction notice")
    if r.pos + 1 < len(r.data):
        r.expect(1)
        if _string(r) != name:
            raise ProtocolError("Unexpected topic name")
    r.expect(-1)
