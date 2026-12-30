# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Account v3 examples shared with Go and Java."""

from pathlib import Path

from coherence import PofFrame
from coherence.serialization import PofSerializer
from tests.pof_types import Account, NewAccount, new_context, old_context

SUFFIXES = (
    "",
    "02420103610462",  # explicit Long(1), compact true and empty string
    "03939c010000416040",  # nested user type 10003
    "0357024d6147a21302",  # Object[] containing a char and a decimal
    "0564",  # explicit null
)


def _opaque_edit(original: bytes, typed: bytes) -> bytes:
    # Feed the unregistered edit to Java after comparing it with the bound v2/v1 reader.
    account = PofFrame(original)
    assert account.property(1) == PofFrame(bytes.fromhex("15422a"))
    replacement = PofFrame(bytes.fromhex("15422b"))
    edited = account.with_property(1, replacement)
    omitted = account.with_property(1, None)
    assert omitted.property(1) is None
    assert omitted.with_property(1, replacement) == edited
    assert edited.data == typed
    assert edited.property(3) == account.property(3)
    return edited.data


def edit_account(suffix: str) -> bytes:
    original = bytes.fromhex("15929c0103004e0341646101422a" + suffix + "40")
    old = PofSerializer(old_context())
    account: Account = old.deserialize(original)
    assert account == Account("Ada", 42) and account.data_version == 3
    assert old.serialize(account) == original
    edited = old.serialize(account.with_changes(balance=43))
    assert edited == bytes.fromhex("15929c0103004e0341646101422b" + suffix + "40")
    return _opaque_edit(original, edited)


def future_records() -> dict[str, bytes]:
    fixtures = Path(__file__).parent / "fixtures/pof/FutureFixtures.hex"
    return {
        name: bytes.fromhex(frame)
        for name, frame in (line.split() for line in fixtures.read_text().splitlines())
        if name.startswith("suffix_")
    }


def edit_future_record(original: bytes) -> bytes:
    serializer = PofSerializer(new_context())
    account: NewAccount = serializer.deserialize(original)
    assert account == NewAccount("EUR", 42, "Ada") and account.data_version == 3
    assert serializer.serialize(account) == original
    edited = serializer.serialize(account.with_changes(balance=43))
    # Property 1 is a Long. Neither the version nor any other byte may change.
    assert edited != original and edited == original.replace(b"\x01\x42\x2a", b"\x01\x42\x2b", 1)
    return _opaque_edit(original, edited)
