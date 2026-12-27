# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Construct typed values and controls using only the public POF API."""

import pytest

from coherence import Extractors, Filters, pof
from coherence.pof import Binary, Compact, Float32, Float64, Int16, Int32, Int32Array, Int64, Octet, UserType
from coherence.serialization import PofSerializer
from tests.unit.pof_manifest import load_manifest


def test_public_types() -> None:
    codec = PofSerializer()
    values = [
        Int16(-2),
        Int32(0),
        Int64(2**53 + 1),
        Float32(0.1),
        Float64(-0.0),
        Octet(255),
        b"abc",
        Binary(b"abc"),
        Int32Array((0, 1)),
        Compact(Int32(1)),
    ]
    assert codec.deserialize(codec.serialize(values)) == values
    assert codec.serialize(b"abc") != codec.serialize(Binary(b"abc"))
    assert codec.serialize(Octet(255)) != codec.serialize(b"\xff")
    for invalid in (1, 1.0):
        with pytest.raises(pof.UnsupportedType):
            codec.serialize(invalid)
    for key in (Int32Array((1,)), Compact(Int32(1)), b"abc"):
        with pytest.raises(pof.UnsupportedType):
            codec.serialize_key(key)


def test_public_types_in_java_records_keys_and_filters() -> None:
    frames = {v["id"]: bytes.fromhex(v["framedHex"]) for v in load_manifest()["vectors"]}
    codec = PofSerializer()
    account = UserType(10002, 2, ((0, "Ada"), (1, Int64(42)), (2, "EUR")))
    assert codec.serialize(account) == frames["account-v2"]
    assert codec.deserialize(frames["account-v2"]) == account
    keys = {Int32(1): "Integer", Int64(1): "Long", True: "Boolean"}
    encoded = codec.serialize_keys(keys)
    assert len(set(encoded)) == 3
    assert [codec.deserialize_key(data) for data in encoded] == list(keys)
    above = Filters.greater(Extractors.identity(), Int32(10))
    assert codec.serialize_control(above, query=True) == frames["greater-identity-ten"]
