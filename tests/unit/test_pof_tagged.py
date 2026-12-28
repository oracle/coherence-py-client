# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Tagged cache values keep their widths, indexes and boxed elements."""

from dataclasses import dataclass
from decimal import Decimal, localcontext
from typing import Any

import pytest

from coherence import _pof as wire
from coherence import pof
from coherence.serialization import PofSerializer
from tests.pof_evolution import edit_future_record
from tests.pof_tagged import VALUES, frames

FRAMES = frames()


@pytest.mark.parametrize("name", VALUES)
def test_java_values(name: str) -> None:
    value = VALUES[name]
    frame = FRAMES[name]
    for codec in (PofSerializer(), PofSerializer(pof.PofContext())):
        assert codec.serialize(value) == frame
        assert codec.deserialize(frame) == value
        for end in range(len(frame)):
            with pytest.raises(pof.PofError):
                codec.deserialize(frame[:end])
        with pytest.raises(pof.UnsupportedType):
            codec.serialize_key(value)
        with pytest.raises(pof.UnsupportedType):
            codec.deserialize_key(frame)


def test_all_future_roots_and_fields() -> None:
    # Raw UserType lets us decode *all* the properties, including the new property 3.
    codec = PofSerializer()
    for name, frame in FRAMES.items():
        item: Any = codec.deserialize(frame)
        assert codec.serialize(item) == frame, name
        if not name.startswith("suffix_"):
            record = FRAMES["suffix_" + name]
            account: pof.UserType = codec.deserialize(record)
            assert account.properties[-1] == (3, item), name
            # Rebuilding v3 explicitly must match the opaque v2 edit checked by Java.
            edited = pof.UserType(10002, 3, ((0, "Ada"), (1, pof.Int64(43)), (2, "EUR"), (3, item)))
            assert codec.serialize(edited) == edit_future_record(record), name


@pytest.mark.parametrize("width,precision,maximum", [(32, 7, 96), (64, 16, 384), (128, 34, 6144)])
def test_decimal_limits(width: int, precision: int, maximum: int) -> None:
    codec = PofSerializer()
    n = 10**precision
    with localcontext() as context:
        context.prec = 2
        for scale in (1 - maximum, maximum):
            for unscaled in (1 - n, 0, n - 1):
                amount = pof.BigDecimal(unscaled, scale)
                assert amount.bits == width
                assert amount.value.as_tuple().exponent == -scale
                assert pof.BigDecimal.from_decimal(amount.value) == amount
                assert codec.deserialize(codec.serialize(amount)) == amount
    for coefficient, scale in [(-n, 0), (n, 0), (1, -maximum), (1, maximum + 1)]:
        with pytest.raises(pof.PofError):
            pof.BigDecimal(coefficient, scale, width)


def test_decimal_width_and_scale() -> None:
    codec = PofSerializer()
    amounts = [pof.BigDecimal(1230, 2, n) for n in (32, 64, 128)]
    assert [codec.serialize(a)[1] for a in amounts] == [0x47, 0x48, 0x49]
    assert codec.deserialize(codec.serialize(amounts)) == amounts
    assert amounts[0] != pof.BigDecimal(123, 1)
    assert pof.BigDecimal.from_decimal(Decimal("-0.00")) == pof.BigDecimal(0, 2)
    for value in ["NaN", "-Infinity", "1e9000", "1" * 35]:
        with pytest.raises(pof.PofError):
            pof.BigDecimal.from_decimal(Decimal(value))


@pytest.mark.parametrize("value", ["", "ab", "🥁", "\ud800", "\udfff", None])
def test_character_bounds(value: Any) -> None:
    with pytest.raises(pof.PofError):
        pof.Char(value)


@pytest.mark.parametrize(
    "values", [((2, None),), ((0, None), (0, None)), ((1, "a"), (0, "b")), ((False, "a"),), ((-1, "a"),)]
)
def test_invalid_sparse_index(values: Any) -> None:
    with pytest.raises(pof.PofError):
        pof.SparseArray(2, values)


def test_typed_container_limits_and_null(monkeypatch: pytest.MonkeyPatch) -> None:
    codec = PofSerializer()
    array = pof.ObjectArray((None, pof.Char("a")))
    value = pof.SparseArray(8, ((1, None), (5, array)))
    assert codec.serialize(array) != codec.serialize([None, pof.Char("a")])
    assert codec.serialize(value) != codec.serialize(pof.SparseArray(8, ((5, array),)))
    frame = codec.serialize(value)
    monkeypatch.setattr(wire, "_MAX_VALUES", 11)  # root + 8 slots + 2 elements
    assert codec.deserialize(frame) == value
    for attr, bound in [("_MAX_VALUES", 10), ("_MAX_DEPTH", 1), ("_MAX_BYTES", len(frame) - 2)]:
        with monkeypatch.context() as limits:
            limits.setattr(wire, attr, bound)
            with pytest.raises(wire.LimitError):
                codec.serialize(value)
            with pytest.raises(wire.LimitError):
                codec.deserialize(frame)


def test_registered_fields_in_results() -> None:
    @dataclass
    class Order:
        amount: pof.BigDecimal | None
        items: pof.ObjectArray | None

    def read(reader: pof.PofReader) -> Order:
        return Order(reader.read_object(0, pof.BigDecimal), reader.read_object(1, pof.ObjectArray))

    def write(writer: pof.PofWriter, order: Order) -> None:
        writer.write_object(0, order.amount, pof.BigDecimal)
        writer.write_object(1, order.items, pof.ObjectArray)

    codec = PofSerializer(pof.PofContext().register(10008, Order, read=read, write=write))
    order = Order(pof.BigDecimal(120, 2), pof.ObjectArray((pof.Char("A"), pof.BigDecimal(12, 1))))
    assert codec.deserialize(codec.serialize(order)) == order
    # A TopN result uses the public list shape, while Order keeps the types in its schema.
    result = pof.ObjectArray((order, pof.BigDecimal(123, 2)))
    assert codec.deserialize_result(codec.serialize(result)) == [order, Decimal("1.23")]
    for obj in (pof.ObjectArray((order,)), pof.SparseArray(1, ((0, order),))):
        assert codec.deserialize(codec.serialize(obj)) == obj
        with pytest.raises(pof.UnsupportedType, match="10008"):
            PofSerializer(pof.PofContext()).deserialize(codec.serialize(obj))
