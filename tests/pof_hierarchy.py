# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Old and new bindings for the same PortableTypeSerializer hierarchy."""

from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from coherence import Options, Session, pof
from coherence.pof import PortableField
from coherence.serialization import PofSerializer

PERSON, REGION, EMPLOYEE = 10110, 10105, 10101


@dataclass(frozen=True, slots=True)
class OldPerson(pof.Evolvable):
    name: str | None


@dataclass(frozen=True, slots=True)
class OldEmployee(OldPerson):
    balance: int


@dataclass(frozen=True, slots=True)
class Person(pof.Evolvable):
    name: str | None
    active: bool


@dataclass(frozen=True, slots=True)
class Region(Person):
    city: str | None


@dataclass(frozen=True, slots=True)
class Employee(Region):
    balance: int
    bonus: pof.Int64 | None


def hierarchy(current: bool) -> pof.PofContext:
    context = pof.PofContext()
    name = PortableField(0, "name", str)
    balance = PortableField(0, "balance", pof.Int64)
    if current:
        context.register_portable(PERSON, Person, version=3, fields=[name, PortableField(4, "active", bool)])
        context.register_portable(REGION, Region, version=1, fields=[PortableField(0, "city", str)])
        context.register_portable(
            EMPLOYEE, Employee, version=5, fields=[balance, PortableField(2, "bonus", pof.Int64, boxed=True)]
        )
    else:
        context.register_portable(PERSON, OldPerson, version=1, fields=[name])
        context.register_portable(EMPLOYEE, OldEmployee, version=2, fields=[balance])
    return context


def frames() -> dict[str, bytes]:
    path = Path(__file__).parent / "fixtures/pof/HierarchyFixtures.hex"
    return {name: bytes.fromhex(data) for name, data in (line.split() for line in path.read_text().splitlines())}


def edits() -> list[str]:
    old, current = PofSerializer(hierarchy(False)), PofSerializer(hierarchy(True))
    java = frames()
    prior: OldEmployee = old.deserialize(java["new"])
    first = old.serialize(prior.with_changes(name="Grace", balance=43))
    upgrade: Employee = current.deserialize(java["old"])
    second = current.serialize(
        upgrade.with_changes(name="Lin", balance=0, active=True, city="Paris", bonus=pof.Int64(0))
    )
    reread: OldEmployee = old.deserialize(second)
    third = old.serialize(reread.with_changes(balance=7))
    assert [first, second, third] == [java[k] for k in ("oldEdit", "upgrade", "secondEdit")]
    # Navigate by level ID, even with an unknown intermediate level.
    opaque = pof.PofFrame(java["new"])
    renamed = opaque.with_property([PERSON, 0], pof.PofFrame(bytes.fromhex("154e054772616365")))
    raised = renamed.with_property([EMPLOYEE, 0], pof.PofFrame(bytes.fromhex("15422b")))
    assert raised.data == first
    assert raised.property(REGION) == opaque.property(REGION)
    changed = pof.PofFrame(second).with_property([EMPLOYEE, 0], pof.PofFrame(bytes.fromhex("154207")))
    assert changed.data == third
    return [data.hex() for data in (raised.data, second, changed.data)]


async def exchange_hierarchy(port: str, version: int) -> None:
    async def open_session(current: bool) -> Session:
        options = Options(address=f"127.0.0.1:{port}", ser_format="pof", pof_context=hierarchy(current))
        return await Session.create(options) if version else Session(options)

    old = await open_session(False)
    try:
        current = await open_session(True)
        try:
            assert old._protocol_version == current._protocol_version == version
            name = f"pof-{uuid4().hex}"
            writer = await current.get_cache(name)
            editor = await old.get_cache(name)
            value = Employee("Ada", True, "London", 42, pof.Int64(1))
            await writer.put("a", value)
            prior = await editor.get("a")
            assert prior == OldEmployee("Ada", 42)
            await editor.put("a", prior.with_changes(name="Grace", balance=43))
            assert await writer.get("a") == value.with_changes(name="Grace", balance=43)
            await editor.put("b", OldEmployee("Lin", 1))
            assert await writer.get("b") == Employee("Lin", False, None, 1, None)
            assert bytes(await writer.encoded().get("a")) == frames()["oldEdit"]
        finally:
            await current.close()
    finally:
        await old.close()
    print(f"verified inherited POF evolution on v{version}")
