# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Uniform application records, fixed-width decimals and opaque RawQuad."""

import pytest

from coherence import _pof as wire
from coherence import pof
from coherence.serialization import PofSerializer
from tests.pof_opaque import ITEM, TAILS, Item, Label, edits, frames, item_context, old_context
from tests.unit.test_pof_future import packed

JAVA = frames()
PREFIX = b"\x15" + packed(10013, 0, 0, -15, 1) + b"x" + packed(3)


def test_java_opaque_edits() -> None:
    assert set(JAVA) == set(TAILS) | {"quad"}
    assert len(edits()) == 10


@pytest.mark.parametrize("data", JAVA.values(), ids=JAVA.keys())
def test_incomplete_tail(data: bytes) -> None:
    old = PofSerializer(old_context())
    for end in range(len(data)):
        with pytest.raises(pof.PofError):
            pof.PofFrame(data[:end])
        with pytest.raises(pof.PofError):
            old.deserialize(data[:end])


@pytest.mark.parametrize("bits,tag,precision,scale", [(32, -8, 7, 96), (64, -9, 16, 384), (128, -10, 34, 6144)])
def test_exact_width(bits: int, tag: int, precision: int, scale: int) -> None:
    declaration = pof.UniformDecimal(bits)
    maximum = 10**precision - 1
    key = pof.BigDecimal(-maximum, 1 - scale, bits)
    value = pof.BigDecimal(maximum, scale, bits)
    codec = PofSerializer()
    data = b"\x15" + packed(-30, tag, tag, 1, -maximum, 1 - scale, maximum, scale)
    amounts = pof.UniformMap(declaration, ((key, value),), declaration)
    assert codec.deserialize(data) == amounts
    assert codec.serialize(amounts) == data
    wrong = pof.BigDecimal(123, 2, 64 if bits == 32 else 32)
    with pytest.raises(pof.PofError):
        codec.serialize(pof.UniformCollection(declaration, (wrong,)))
    for coefficient, exponent in ((maximum + 1, 0), (0, scale + 1), (0, -scale)):
        with pytest.raises(pof.PofError):
            pof.PofFrame(b"\x15" + packed(-25, tag, 1, coefficient, exponent))


@pytest.mark.parametrize("size", [0, 1, 15, 17])
def test_quad_size(size: int) -> None:
    with pytest.raises(pof.PofError):
        pof.PofFrame(b"\x15\x46" + bytes(size))


def test_quad_is_opaque() -> None:
    old = PofSerializer(old_context())
    quad = b"\x46" + bytes(range(16))
    data = PREFIX + quad + b"\x40"
    assert pof.PofFrame(data).property(3) == pof.PofFrame(b"\x15" + quad)
    assert old.serialize(old.deserialize(data)) == data
    with pytest.raises(pof.UnsupportedType):
        old.deserialize(b"\x15" + quad)
    with pytest.raises(pof.UnsupportedType):
        PofSerializer().deserialize(JAVA["quad"])


@pytest.mark.parametrize(
    "obj",
    [
        pof.ObjectArray((), ITEM),
        pof.SparseArray(0, (), ITEM),
        pof.UniformCollection(ITEM, ()),
        pof.UniformMap(ITEM, ()),
        pof.UniformMap(str, (), ITEM),
        TAILS["mapping"],
    ],
)
def test_registration_even_when_empty(obj: object) -> None:
    typed = PofSerializer(item_context())
    data = typed.serialize(obj)
    assert typed.deserialize(data) == obj
    assert bytes(pof.PofFrame(data)) == data
    for unbound in (PofSerializer(), PofSerializer(old_context())):
        with pytest.raises(pof.UnsupportedType, match="10012"):
            unbound.serialize(obj)
        with pytest.raises(pof.UnsupportedType, match="10012"):
            unbound.deserialize(data)
    with pytest.raises(pof.UnsupportedType):
        typed.serialize_key(obj)


def test_wrong_declaration() -> None:
    codec = PofSerializer(item_context())
    for type_id in (999, 2**31, -1, True):
        with pytest.raises(pof.PofError):
            pof.UniformRecord(type_id)
    with pytest.raises(pof.PofError):
        pof.UniformDecimal(16)
    for wrong in (None, Label("a"), pof.UserType(10012, 0, ())):
        with pytest.raises(pof.PofError):
            codec.serialize(pof.ObjectArray((wrong,), ITEM))


def test_nested_records_and_duplicate_keys() -> None:
    codec = PofSerializer(item_context())
    obj = pof.UniformMap(ITEM, ((Item("A"), pof.UniformMap(str, (("x", Item("B")),), ITEM)),))
    data = codec.serialize(obj)
    assert codec.deserialize(data) == obj
    assert bytes(pof.PofFrame(data)) == data
    with pytest.raises(pof.PofError, match="Duplicate"):
        codec.serialize(pof.UniformMap(ITEM, ((Item("A"), None), (Item("A"), None))))
    data = b"\x15" + packed(-29, 10012, 2) + 2 * packed(0, 0, -37, -1, -37)
    with pytest.raises(pof.PofError, match="Duplicate"):
        codec.deserialize(data)
    with pytest.raises(pof.PofError, match="Duplicate"):
        pof.PofFrame(data)


@pytest.mark.parametrize(
    "payload",
    [
        packed(-23, 999, 0),
        packed(-23, 10012, 1, -1, -1),
        packed(-25, 10012, 1, 0, 1, -37, 1, -37, -1),
        packed(-27, 10012, 2, 2, 0, -1, -1),
        packed(-23, 10012, 1, 0, 0, -32, 1, -1),
        packed(-23, -10, 1, 10**34, 0),
        packed(-25, -10, 1, 1, 6145),
        packed(-23, -10, 1) + b"\x80\x00\x00",
        packed(-7) + bytes(15),
    ],
)
def test_invalid_unread_fields(payload: bytes) -> None:
    data = PREFIX + payload + b"\x40"
    with pytest.raises(pof.PofError):
        pof.PofFrame(data)
    with pytest.raises(pof.PofError):
        PofSerializer(old_context()).deserialize(data)


def test_combined_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    old = PofSerializer(old_context())
    data = JAVA["sparse"]
    # Holder, label and sparse container, eleven slots (including holes)
    # and two strings inside the present records.
    monkeypatch.setattr(wire, "_MAX_VALUES", 16)
    obj: Label = old.deserialize(data)
    frame = pof.PofFrame(data)
    assert old.serialize(obj) == data
    for attr, bound in (("_MAX_VALUES", 15), ("_MAX_DEPTH", 2), ("_MAX_BYTES", len(data) - 2)):
        with monkeypatch.context() as limits:
            limits.setattr(wire, attr, bound)
            with pytest.raises(wire.LimitError):
                old.deserialize(data)
            with pytest.raises(wire.LimitError):
                old.serialize(obj)
            with pytest.raises(wire.LimitError):
                pof.PofFrame(data)
    monkeypatch.setattr(wire, "_MAX_BYTES", len(data) - 1)
    with pytest.raises(wire.LimitError):
        old.serialize(obj.with_changes(label="longer than sparse"))
    with pytest.raises(wire.LimitError):
        frame.with_property(0, pof.PofFrame(old.serialize("longer than sparse")))


def test_independent_versions_in_uniform_collection() -> None:
    # Each element omits only the type ID. Preserve two different versions
    # and unread tails even when editing just the second record.
    header = b"\x15" + packed(-23, 10013, 2)
    first = packed(1) + JAVA["mapping"][5:]
    second = packed(3) + JAVA["quad"][5:]
    codec = PofSerializer(old_context())
    collection: pof.UniformCollection = codec.deserialize(header + first + second)
    a, b = collection.values
    assert isinstance(a, Label) and isinstance(b, Label)
    assert (a.data_version, b.data_version) == (1, 3)
    updated = pof.UniformCollection(collection.element_type, (a, b.with_changes(label="edit")))
    assert codec.serialize(updated) == header + first + second.replace(b"quad", b"edit")


def test_uniform_portable_hierarchy() -> None:
    from tests import pof_hierarchy

    codec = PofSerializer(pof_hierarchy.hierarchy(False))
    java = pof_hierarchy.frames()
    header = b"\x15" + packed(-25, pof_hierarchy.EMPLOYEE, 1)
    body = 1 + len(packed(pof_hierarchy.EMPLOYEE))
    array: pof.ObjectArray = codec.deserialize(header + java["new"][body:])
    (employee,) = array.values
    assert isinstance(employee, pof_hierarchy.OldEmployee)
    changed = pof.ObjectArray((employee.with_changes(name="Grace", balance=43),), array.element_type)
    assert codec.serialize(changed) == header + java["oldEdit"][body:]
