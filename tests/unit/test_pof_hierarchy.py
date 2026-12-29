# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

from dataclasses import asdict, dataclass
from typing import Any

import pytest

from coherence import _pof as wire
from coherence import pof
from coherence.pof import PofContext, PofError, PortableField, UnsupportedType, UserType
from coherence.serialization import PofSerializer
from tests.pof_hierarchy import (
    EMPLOYEE,
    PERSON,
    REGION,
    Employee,
    OldEmployee,
    OldPerson,
    Person,
    edits,
    frames,
    hierarchy,
)

JAVA = frames()


def test_levels_match_java_and_evolve_independently() -> None:
    old, current = PofSerializer(hierarchy(False)), PofSerializer(hierarchy(True))
    assert old.serialize(OldEmployee("Ada", 1)) == JAVA["old"]
    assert current.serialize(Person(None, False)) == JAVA["base"]
    assert current.serialize(Employee(None, False, None, 0, None)) == JAVA["defaults"]
    employee = Employee("Ada", True, "London", 42, pof.Int64(1))
    assert current.serialize(employee) == JAVA["new"]
    assert employee.data_version_for(PERSON) == 0
    assert current.deserialize_result(JAVA["new"]) == employee
    assert current.deserialize(JAVA["defaults"]) == Employee(None, False, None, 0, None)
    older: OldEmployee = old.deserialize(JAVA["new"])
    assert asdict(older) == {"name": "Ada", "balance": 42}
    assert older.data_version == 5
    assert [older.data_version_for(k) for k in (PERSON, REGION, EMPLOYEE)] == [3, 1, 5]
    assert old.serialize(older) == JAVA["new"]
    assert old.serialize(older.with_changes(name="Grace", balance=43)) == JAVA["oldEdit"]
    assert current.deserialize(JAVA["oldEdit"]) == employee.with_changes(name="Grace", balance=43)
    newer: Employee = current.deserialize(JAVA["old"])
    assert newer == Employee("Ada", False, None, 1, None)
    assert [newer.data_version_for(k) for k in (PERSON, REGION, EMPLOYEE)] == [1, 0, 2]
    assert [bytes.fromhex(x) for x in edits()] == [JAVA[k] for k in ("oldEdit", "upgrade", "secondEdit")]
    with pytest.raises(PofError, match="different registration"):
        PofSerializer(hierarchy(False)).serialize(older)


def test_unregistered_levels_and_fields_stay_opaque() -> None:
    def unexpected(reader: pof.PofReader) -> Any:
        raise AssertionError("unread record materialized")

    class Future:
        pass

    codec = PofSerializer(hierarchy(False).register(12000, Future, read=unexpected, write=lambda w, v: None))
    opaque = UserType(12000, 7, ((3, pof.Int64(0)), (5, None)))

    def frame(name: str, balance: int) -> bytes:
        levels = (
            (EMPLOYEE, UserType(EMPLOYEE, 9, ((0, pof.Int64(balance)), (3, opaque)))),
            (REGION, UserType(REGION, 6, ((1, [opaque]),))),
            (PERSON, UserType(PERSON, 4, ((0, name), (1, opaque)))),
            (13000, UserType(13000, 0, ())),
        )
        return wire.encode(UserType(EMPLOYEE, 0, levels))

    back: OldEmployee = codec.deserialize(frame("Ada", 1))
    assert codec.serialize(back.with_changes(name="Lin", balance=0)) == frame("Lin", 0)
    assert codec.deserialize(codec.serialize([back])) == [back]


def test_combined_known_and_unknown_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    codec = PofSerializer(hierarchy(False))
    value: OldEmployee = codec.deserialize(JAVA["new"])
    # Outer + 3 levels + 5 properties, including the unknown middle level.
    monkeypatch.setattr(wire, "_MAX_VALUES", 9)
    assert codec.serialize(codec.deserialize(JAVA["new"])) == JAVA["new"]
    monkeypatch.setattr(wire, "_MAX_VALUES", 8)
    with pytest.raises(wire.LimitError):
        codec.deserialize(JAVA["new"])
    with pytest.raises(wire.LimitError):
        codec.serialize(value)
    monkeypatch.setattr(wire, "_MAX_VALUES", 100)
    monkeypatch.setattr(wire, "_MAX_DEPTH", 2)
    with pytest.raises(wire.LimitError):
        codec.serialize([value])
    monkeypatch.setattr(wire, "_MAX_BYTES", len(JAVA["new"]) - 1)
    with pytest.raises(wire.LimitError):
        codec.serialize(value.with_changes(name="Grace"))


@pytest.mark.parametrize(
    "record",
    [
        UserType(EMPLOYEE, 1, ()),
        UserType(EMPLOYEE, 0, ()),
        UserType(EMPLOYEE, 0, ((0, "flat"),)),
        UserType(EMPLOYEE, 0, ((EMPLOYEE, None),)),
        UserType(EMPLOYEE, 0, ((EMPLOYEE, UserType(PERSON, 0, ())),)),
        UserType(EMPLOYEE, 0, ((EMPLOYEE, UserType(EMPLOYEE, 0, ((0, "wrong"),))),)),
        UserType(EMPLOYEE, 0, ((PERSON, UserType(PERSON, 1, ())),)),
    ],
)
def test_reject_malformed_hierarchies(record: UserType) -> None:
    with pytest.raises(PofError):
        PofSerializer(hierarchy(False)).deserialize(wire.encode(record))


def test_reject_bad_future_level_before_forwarding() -> None:
    codec = PofSerializer(hierarchy(False))
    for replacement in (b"\x5e\x01", b"\x5f\x00", b"\x42\x80\x00", b"\x64\x00\x64"):
        with pytest.raises(PofError):
            codec.deserialize(JAVA["new"].replace(b"\x4e\x06London", replacement))
    for end in range(len(JAVA["new"])):
        with pytest.raises(PofError):
            codec.deserialize(JAVA["new"][:end])


def test_registration_collisions_and_snapshot() -> None:
    ctx = PofContext()
    name = PortableField(0, "name", str)
    balance = PortableField(0, "balance", pof.Int64)
    with pytest.raises(PofError, match="base"):
        ctx.register_portable(EMPLOYEE, OldEmployee, fields=[balance])
    ctx.register_portable(PERSON, OldPerson, version=1, fields=[name])
    before = PofSerializer(ctx)
    with pytest.raises(PofError, match="Duplicate"):
        ctx.register(PERSON, Person, read=lambda r: Person(None, False), write=lambda w, v: None)
    with pytest.raises(PofError, match="Duplicate"):
        ctx.register_portable(REGION, OldPerson, fields=[name])
    for fields in ([], [name], [balance, balance], [balance, PortableField(1, "balance", str)]):
        with pytest.raises(PofError):
            ctx.register_portable(EMPLOYEE, OldEmployee, fields=fields)
    ctx.register_portable(EMPLOYEE, OldEmployee, version=2, fields=[balance])
    with pytest.raises(UnsupportedType):
        before.deserialize(JAVA["old"])
    assert PofSerializer(ctx).serialize(OldEmployee("Ada", 1)) == JAVA["old"]
    with pytest.raises(PofError, match="Duplicate"):
        ctx.register_portable(EMPLOYEE, Employee, fields=[])
    with pytest.raises(PofError, match="Unexpected registered type"):
        PofSerializer(
            ctx.register(REGION, Person, read=lambda r: Person(None, False), write=lambda w, v: None)
        ).deserialize(JAVA["new"])


def test_bad_declarations_and_nested_registered_property() -> None:
    @dataclass(frozen=True)
    class Shadow(OldPerson):
        name: str | None

    @dataclass(frozen=True)
    class Envelope(pof.Evolvable):
        count: int
        item: OldEmployee | None

    ctx = hierarchy(False)
    with pytest.raises(PofError, match="shadow"):
        ctx.register_portable(12000, Shadow, fields=[])
    with pytest.raises(PofError):
        ctx.register_portable(0x7FFFFFFF, Envelope, fields=[])
    with pytest.raises(PofError):
        ctx.register_portable(12000, object, fields=[])
    with pytest.raises(PofError):
        PortableField(-1, "count", pof.Int32)
    with pytest.raises(PofError):
        PortableField(0, "data_version", str)
    with pytest.raises(PofError):
        PortableField(0, "count", int)
    with pytest.raises(PofError):
        ctx.register_portable(12000, Envelope, fields=[PortableField(0, "item", Employee, boxed=True)])
    ctx.register_portable(
        12000,
        Envelope,
        fields=[PortableField(0, "count", pof.Int32), PortableField(1, "item", OldEmployee, boxed=True)],
    )
    codec = PofSerializer(ctx)
    value = Envelope(1, codec.deserialize(JAVA["new"]))
    assert codec.serialize(codec.deserialize(codec.serialize(value))) == codec.serialize(value)
    with pytest.raises(PofError):
        codec.serialize(value.with_changes(count=True))
