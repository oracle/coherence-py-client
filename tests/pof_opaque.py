# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Java records with a field unknown to the old Python binding."""

from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from coherence import Options, Session, pof
from coherence.serialization import PofSerializer


@dataclass
class Item:
    value: str | None


@dataclass
class Label(pof.Evolvable):
    label: str | None


def old_context() -> pof.PofContext:
    # Deliberately omit Item. The wire version of both Java records is zero.
    return pof.PofContext().register(
        10013, Label, read=lambda r: Label(r.read_string(0)), write=lambda w, obj: w.write_string(0, obj.label)
    )


def item_context() -> pof.PofContext:
    return pof.PofContext().register(
        10012, Item, read=lambda r: Item(r.read_string(0)), write=lambda w, obj: w.write_string(0, obj.value)
    )


def frames() -> dict[str, bytes]:
    path = Path(__file__).parent / "fixtures/pof/OpaqueFixtures.hex"
    return {name: bytes.fromhex(data) for name, data in (line.split() for line in path.read_text().splitlines())}


ITEM = pof.UniformRecord(10012)
DECIMAL = pof.UniformDecimal(128)
ROWS = (Item("A"), Item("B"))
AMOUNTS = (pof.BigDecimal(125, 2, 128), pof.BigDecimal(-350, 2, 128))
TAILS: dict[str, object] = {
    "uniform-long": pof.UniformCollection(pof.Int64, (pof.Int64(1), pof.Int64(2))),
    "tagged-record": list(ROWS),
    "tagged-decimal": [pof.BigDecimal(125, 2), pof.BigDecimal(-350, 2)],
    "uniform-record": pof.UniformCollection(ITEM, ROWS),
    "uniform-decimal": pof.UniformCollection(DECIMAL, AMOUNTS),
    "array": pof.ObjectArray(ROWS, ITEM),
    "amounts": pof.ObjectArray(AMOUNTS, DECIMAL),
    "sparse": pof.SparseArray(11, ((4, ROWS[0]), (10, ROWS[1])), ITEM),
    "mapping": pof.UniformMap(ITEM, ((ROWS[1], AMOUNTS[0]),), DECIMAL),
}


def edits() -> list[str]:
    old, typed = PofSerializer(old_context()), PofSerializer(item_context())
    results = []
    for name, data in frames().items():
        original = pof.PofFrame(data)
        obj: Label = old.deserialize(data)
        assert obj.label == name and old.serialize(obj) == data
        edited = old.serialize(obj.with_changes(label="edited"))
        rebuilt = original.with_property(0, pof.PofFrame(typed.serialize("edited")))
        if name != "quad":
            tail = original.property(3)
            assert tail is not None and typed.deserialize(bytes(tail)) == TAILS[name]
            rebuilt = rebuilt.with_property(3, pof.PofFrame(typed.serialize(TAILS[name])))
        assert bytes(rebuilt) == edited and rebuilt.property(3) == original.property(3)
        results.append(edited.hex())
    return results


async def opaque_controls(port: str, version: int) -> None:
    options = Options(address=f"127.0.0.1:{port}", ser_format="pof", pof_context=old_context())
    session = await Session.create(options) if version else Session(options)
    try:
        assert session._protocol_version == version
        cache = await session.get_cache(f"pof-opaque-{uuid4().hex}")
        raw = cache.encoded()
        for (name, data), expected in zip(frames().items(), edits(), strict=True):
            original = pof.PofFrame(data)
            assert await raw.put(name, original) is None
            assert await raw.get(name) == original
            obj = await cache.get(name)
            assert isinstance(obj, Label) and obj.label == name
            assert await cache.put(name, obj.with_changes(label="edited")) == obj
            assert await raw.get(name) == pof.PofFrame(bytes.fromhex(expected))
            assert await cache.remove(name) == Label("edited")
        print(f"verified 10 opaque POF fields and edits on v{version} to pof")
    finally:
        await session.close()
