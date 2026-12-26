# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Shared Python bindings for the Java S1 key and S2 Account."""

from dataclasses import dataclass

from coherence.pof import Evolvable, PofContext, PofReader, PofWriter


@dataclass
class NewAccount(Evolvable):
    # Intentionally declared in reverse order.
    currency: str | None
    balance: int
    owner: str | None


def new_context() -> PofContext:
    def read(reader: PofReader) -> NewAccount:
        return NewAccount(owner=reader.read_string(0), balance=reader.read_int64(1), currency=reader.read_string(2))

    def write(writer: PofWriter, account: NewAccount) -> None:
        writer.write_string(0, account.owner)
        writer.write_int64(1, account.balance)
        writer.write_string(2, account.currency)

    return PofContext().register(10002, NewAccount, version=2, read=read, write=write)


@dataclass(frozen=True)
class Key:
    id: int
    tenant: str | None


def register_key(context: PofContext) -> None:
    def write(writer: PofWriter, key: Key) -> None:
        writer.write_string(0, key.tenant)
        writer.write_int64(1, key.id)

    context.register(10001, Key, read=lambda r: Key(tenant=r.read_string(0), id=r.read_int64(1)), write=write)
