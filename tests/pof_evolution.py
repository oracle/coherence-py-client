# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Shared Account v3 cases from Go's TestEvolutionPreservesOpaqueBytes."""

from coherence.serialization import PofSerializer
from tests.pof_types import Account, old_context

SUFFIXES = (
    "",
    "02420103610462",  # explicit Long(1), compact true and empty string
    "03939c010000416040",  # nested user type 10003
    "0357024d6147a21302",  # Object[] containing a char and a decimal
    "0564",  # explicit null
)


def edit_account(suffix: str) -> bytes:
    original = bytes.fromhex("15929c0103004e0341646101422a" + suffix + "40")
    old = PofSerializer(old_context())
    account: Account = old.deserialize(original)
    assert account == Account("Ada", 42) and account.data_version == 3
    assert old.serialize(account) == original
    edited = old.serialize(account.with_changes(balance=43))
    assert edited == bytes.fromhex("15929c0103004e0341646101422b" + suffix + "40")
    return edited
