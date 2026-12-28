# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

from dataclasses import asdict, dataclass
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from coherence import Options, Session
from coherence import _pof as wire
from coherence.pof import Evolvable, PofContext, PofError, PofReader, PofWriter, UnsupportedType
from coherence.serialization import PofSerializer
from tests.pof_evolution import SUFFIXES, edit_account
from tests.pof_types import (
    Account,
    Key,
    NewAccount,
    new_context,
    old_context,
    read_account,
    register_key,
    write_account,
)
from tests.unit.pof_manifest import load_manifest

S1 = load_manifest()
FRAMES = {vector["id"]: bytes.fromhex(vector["framedHex"]) for vector in S1["vectors"]}
V1 = FRAMES["account-v1"]
V2 = FRAMES[S1["evolution"]["input"]]
EDITED = FRAMES[S1["evolution"]["expected"]]
KEY = FRAMES["composite-key"]
CASES = S1["portable"]


def test_java_evolution() -> None:
    context = old_context()
    old, new = PofSerializer(context), PofSerializer(new_context())
    assert old.serialize(Account("Ada", 42)) == V1
    assert new.serialize(NewAccount("EUR", 42, "Ada")) == V2
    incoming: Account = old.deserialize(V2)
    assert incoming.data_version == 2
    assert asdict(incoming) == {"owner": "Ada", "balance": 42}
    edited = incoming.with_changes(balance=int(S1["evolution"]["update"]["balance"]))
    assert PofSerializer(context).serialize(edited) == EDITED
    assert old.serialize(incoming) == V2
    assert new.deserialize(EDITED) == NewAccount("EUR", 43, "Ada")
    with pytest.raises(PofError, match="different registration"):
        PofSerializer(old_context()).serialize(edited)

    promoted: NewAccount = new.deserialize(V1)
    assert promoted.data_version == 1
    assert promoted == NewAccount(None, 42, "Ada")
    promoted.currency = "EUR"
    assert new.serialize(promoted) == V2


def test_unknown_properties_are_verbatim_and_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    native = PofSerializer(old_context())
    # A noncanonical NaN payload would change if the unknown fields were re-encoded.
    suffix = bytes.fromhex("02457ff8000000000001036a40")
    incoming: Account = native.deserialize(V2[:-7] + suffix)
    assert native.serialize(incoming.with_changes(balance=43)) == EDITED[:-7] + suffix
    wrapped = native.serialize([incoming])
    monkeypatch.setattr(wire, "_MAX_VALUES", 5)
    assert native.serialize(incoming) == V2[:-7] + suffix
    with pytest.raises(wire.LimitError):
        native.serialize([incoming])
    with pytest.raises(wire.LimitError):
        native.deserialize(wrapped)


@pytest.mark.asyncio
async def test_session_snapshots_are_independent() -> None:
    with pytest.raises(ValueError, match="pof_context"):
        Session(Options(pof_context=old_context()))
    context = old_context()
    with (
        patch("coherence.client.grpc.aio.insecure_channel") as channel,
        patch("coherence.client.watch_channel_state", new_callable=AsyncMock),
    ):
        channel.return_value.close = AsyncMock()
        old = Session(Options(ser_format="pof", pof_context=context))
        new = Session(Options(ser_format="pof", pof_context=new_context()))
        try:
            assert old._serializer.deserialize(V2) == Account("Ada", 42)
            assert new._serializer.deserialize(V2) == NewAccount("EUR", 42, "Ada")
            register_key(context)
            with pytest.raises(UnsupportedType, match="10001"):
                old._serializer.deserialize(KEY)
            assert PofSerializer(context).deserialize(KEY) == Key(2**53 + 1, "west")
            assert isinstance(PofSerializer().deserialize(V2), wire.UserType)
        finally:
            await old.close()
            await new.close()


def test_composite_key_and_nested_records() -> None:
    context = old_context()
    register_key(context)
    native = PofSerializer(context)
    key = Key(2**53 + 1, "west")
    assert native.serialize(key) == KEY
    value = {key: [Account("Ada", 42)]}
    assert native.deserialize(native.serialize(value)) == value


@pytest.mark.parametrize("case", CASES["vectors"], ids=lambda case: case["id"])
def test_java_property_encodings(case: dict[str, Any]) -> None:
    @dataclass
    class Sample:
        values: list[Any]

    def write(writer: PofWriter, sample: Sample) -> None:
        methods = {
            "writeInt": writer.write_int32,
            "writeLong": writer.write_int64,
            "writeBoolean": writer.write_boolean,
            "writeString": writer.write_string,
        }
        for (method, index, _), value in zip(case["calls"], sample.values, strict=True):
            methods[method](index, value)

    def read(reader: PofReader) -> Sample:
        methods = {
            "writeInt": reader.read_int32,
            "writeLong": reader.read_int64,
            "writeBoolean": reader.read_boolean,
            "writeString": reader.read_string,
        }
        return Sample([methods[method](index) for method, index, _ in case["calls"]])

    context = PofContext().register(CASES["typeId"], Sample, version=CASES["version"], read=read, write=write)
    native = PofSerializer(context)
    expected = Sample([int(v) if name in {"writeInt", "writeLong"} else v for name, _, v in case["calls"]])
    data = bytes.fromhex(case["framedHex"])
    assert native.serialize(expected) == data
    assert native.deserialize(data) == expected


@pytest.mark.parametrize("type_id", [-1, 0, 999, 2**31, True])
def test_reject_reserved_and_invalid_ids(type_id: int) -> None:
    with pytest.raises(PofError, match="type ID"):
        PofContext().register(type_id, Account, read=read_account, write=write_account)


def test_invalid_registrations() -> None:
    context = old_context()
    for type_id, cls in [(10002, Key), (10003, Account), (10004, int)]:
        with pytest.raises(PofError, match="Duplicate|application class"):
            context.register(type_id, cls, read=lambda r: cls(), write=lambda w, v: None)
    with pytest.raises(PofError, match="version"):
        PofContext().register(1000, Account, version=-1, read=read_account, write=write_account)


def test_unknown_or_incompatible_type() -> None:
    class Tag(str):
        pass

    native = PofSerializer(old_context())
    for value in [Tag("Ada"), NewAccount("EUR", 42, "Ada"), wire.decode(V1)]:
        with pytest.raises(UnsupportedType):
            native.serialize([value])
    with pytest.raises(UnsupportedType, match="10001"):
        native.deserialize(KEY)
    with pytest.raises(PofError, match="Int64"):
        native.deserialize(wire.encode(wire.UserType(10002, 1, ((1, wire.Int32(42)),))))
    with pytest.raises(PofError, match="signed 64-bit"):
        native.serialize(Account("Ada", 2**63))
    with pytest.raises(PofError, match="Expected integer"):
        native.serialize(Account("Ada", True))


def test_reject_lossy_callbacks() -> None:
    def wrong_writer(writer: PofWriter, account: Account) -> None:
        writer.write_string(0, account.owner)
        writer.write_int32(1, account.balance)

    native = PofSerializer(PofContext().register(10002, Account, read=read_account, write=wrong_writer))
    with pytest.raises(PofError, match="would lose"):
        native.serialize(native.deserialize(V2))
    skipped = PofContext().register(10002, Account, read=lambda r: Account(None, r.read_int64(1)), write=write_account)
    with pytest.raises(PofError, match="skipped property"):
        PofSerializer(skipped).deserialize(V2)

    shared = Account("Ada", 42)
    cached = PofContext().register(10002, Account, read=lambda r: shared, write=write_account)
    with pytest.raises(PofError, match="fresh"):
        PofSerializer(cached).deserialize(wire.encode([wire.decode(V2), wire.decode(V1)]))
    non_evolvable = PofContext()
    register_key(non_evolvable)
    with pytest.raises(PofError, match="Evolvable"):
        PofSerializer(non_evolvable).deserialize(wire.encode(wire.UserType(10001, 1, ())))


@pytest.mark.parametrize("index", [-1, 0, 2**31 - 1])
def test_reject_invalid_indexes(index: int) -> None:
    def write(writer: PofWriter, account: Account) -> None:
        writer.write_string(0, account.owner)
        writer.write_int64(index, account.balance)

    def read(reader: PofReader) -> Account:
        return Account(reader.read_string(0), reader.read_int64(index))

    native = PofSerializer(PofContext().register(10002, Account, read=read, write=write))
    with pytest.raises(PofError, match="Property index"):
        native.serialize(Account("Ada", 42))
    with pytest.raises(PofError, match="Property index"):
        native.deserialize(V2)


def test_boxed_properties_and_nested_layout() -> None:
    @dataclass
    class Envelope(Evolvable):
        value: Account | None
        flag: bool | None

    def read(r: PofReader) -> Envelope:
        return Envelope(r.read_object(0, Account), r.read_object(1, bool))

    def write(w: PofWriter, value: Envelope) -> None:
        w.write_object(0, value.value, Account)
        w.write_object(1, value.flag, bool)

    native = PofSerializer(old_context().register(10003, Envelope, read=read, write=write))
    # Java writeObject keeps explicit nulls, even on later properties.
    assert wire.decode(native.serialize(Envelope(None, None))) == wire.UserType(10003, 0, ((0, None), (1, None)))
    for original in [Envelope(None, None), Envelope(Account("Ada", 42), False)]:
        assert native.deserialize(native.serialize(original)) == original

    def changed(w: PofWriter, value: Envelope) -> None:
        w.write_object(0, value.value, Account)
        w.write_boolean(1, bool(value.flag))

    other = PofSerializer(old_context().register(10003, Envelope, read=read, write=changed))
    with pytest.raises(PofError, match="would lose"):
        other.serialize(other.deserialize(native.serialize(Envelope(None, False))))

    def nested(w: PofWriter, value: Envelope) -> None:
        w.write_object(10002, value.value, Account)

    unsupported = PofSerializer(old_context().register(10003, Envelope, read=read, write=nested))
    with pytest.raises(UnsupportedType, match="@PortableType"):
        unsupported.serialize(Envelope(Account("Ada", 42), None))
    with pytest.raises(UnsupportedType, match="@PortableType"):
        unsupported.deserialize(wire.encode(wire.UserType(10003, 0, ((10002, wire.decode(V2)),))))


@pytest.mark.parametrize("suffix", SUFFIXES)
def test_opaque_future_properties(suffix: str) -> None:
    edit_account(suffix)


@pytest.mark.parametrize("suffix", ["025f00", "025e00", "0242010261", "024e05ff", "03610261"])
def test_invalid_future_properties(suffix: str) -> None:
    with pytest.raises(PofError):
        PofSerializer(old_context()).deserialize(bytes.fromhex("15929c0103004e03416461" + suffix + "40"))


def test_opaque_suffix_uses_no_application_readers() -> None:
    class Future:
        pass

    def unexpected(reader: PofReader) -> Future:
        raise AssertionError("Unread properties must not invoke registered readers")

    native = PofSerializer(old_context().register(10003, Future, read=unexpected, write=lambda w, v: None))
    # The following element belongs to the parent, outside the Account suffix.
    frame = bytes.fromhex("155502929c0103004e0341646101422a03939c0100004160404061")
    values = native.deserialize(frame)
    assert values[0] == Account("Ada", 42)
    assert native.serialize(values) == frame

    def read_nested(r: PofReader) -> Account:
        account = read_account(r)
        r.read_object(3, Future)
        return account

    requires_nested = PofSerializer(PofContext().register(10002, Account, read=read_nested, write=write_account))
    with pytest.raises(UnsupportedType, match="10003"):
        requires_nested.deserialize(frame)


def test_future_data_shares_parent_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    # Account + owner + array + char + decimal. The zero balance was omitted.
    frame = bytes.fromhex("15929c0103004e034164610357024d6147a2130240")
    native = PofSerializer(old_context())
    account = native.deserialize(frame)
    assert account == Account("Ada", 0)
    edited = account.with_changes(balance=43)
    for name, limit in [("_MAX_VALUES", 5), ("_MAX_BYTES", len(frame) - 1)]:
        with monkeypatch.context() as limits:
            limits.setattr(wire, name, limit)
            assert native.serialize(native.deserialize(frame)) == frame
            with pytest.raises(wire.LimitError):
                native.serialize(edited)
            limits.setattr(wire, name, limit - 1)
            with pytest.raises(wire.LimitError):
                native.deserialize(frame)

    nested = native.serialize([account])
    monkeypatch.setattr(wire, "_MAX_DEPTH", 2)
    assert native.serialize(native.deserialize(frame)) == frame
    with pytest.raises(wire.LimitError):
        native.serialize([account])
    with pytest.raises(wire.LimitError):
        native.deserialize(nested)
