# Copyright (c) 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""New Java model -> old Python edit -> independent Java model readback."""

import json
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import patch
from uuid import uuid4
from xml.etree import ElementTree as ET

from coherence import Options, Session, messages_pb2, serialization, services_pb2_grpc
from coherence.serialization import JsonEvolvable, mappings, proxy


class OldRecord(JsonEvolvable):
    label: str
    child: Any
    __slots__ = ("label", "child")
    json_fields = ("label", "child")


def configure_json_evolution(classes: str) -> None:
    root = Path(classes)
    aliases = root / "META-INF/type-aliases.properties"
    aliases.parent.mkdir(exist_ok=True)
    with aliases.open("a") as target:
        target.write("\njsonEvolution.Record=grpc.client.interop.JsonEvolutionFixtures$Record\n")
    config = root / "grpc/client/interop/conversion/pof-config.xml"
    mapping = ET.parse(config)
    types = mapping.find("{*}user-type-list")
    assert types is not None
    ns = "{http://xmlns.oracle.com/coherence/coherence-pof-config}"
    item = ET.SubElement(types, ns + "user-type")
    ET.SubElement(item, ns + "type-id").text = "10011"
    ET.SubElement(item, ns + "class-name").text = "grpc.client.interop.JsonEvolutionFixtures$Record"
    mapping.write(config, encoding="utf-8")


async def json_evolution(port: str, version: int, service: str, storage: Any) -> None:
    name = f"{service}-json-evolution-{uuid4().hex}"
    with (
        patch.dict(serialization._type_to_alias),
        patch.dict(serialization._alias_to_type),
        patch.dict(serialization._attribute_mappings),
        patch.dict(serialization._attribute_mappings_rev),
    ):
        proxy("jsonEvolution.Record")(OldRecord)
        mappings({"label": "name"})(OldRecord)
        options = Options(address=f"127.0.0.1:{port}", ready_timeout_seconds=5)
        session = await Session.create(options) if version else Session(options)
        try:
            cache: Any = await session.get_cache(name)
            assert storage.request(f"json-evolution {name} seed one", "JSON-EVOLUTION") == "seed one exact"
            raw_reader = services_pb2_grpc.NamedCacheServiceStub(session._channel)

            async def raw() -> dict[str, Any]:
                reply = await raw_reader.get(
                    messages_pb2.GetRequest(cache=name, scope=session.scope, format="json", key=b'\x15"one"')
                )
                assert reply.present
                return json.loads(reply.value[1:], parse_float=Decimal)

            projected = await raw()
            assert "nullable" not in projected["future"]
            assert "null" not in projected["future"]["nested"][0]
            assert projected["future"]["nested"][-1] is None
            original = await cache.get("one")
            assert isinstance(original, OldRecord) and original.label == "before"
            assert isinstance(original.child, OldRecord) and original.child.label == "child-before"
            edited = original.with_changes(label="after", child=original.child.with_changes(label="child-after"))
            prior = await cache.put("one", edited)
            assert prior.label == "before"
            projected["name"] = "after"
            projected["child"]["name"] = "child-after"
            assert await raw() == projected
            assert storage.request(f"json-evolution {name} check one", "JSON-EVOLUTION") == "check one exact"
            await cache.put_all({"two": edited, "three": edited})
            for key in ("two", "three"):
                assert storage.request(f"json-evolution {name} check {key}", "JSON-EVOLUTION") == f"check {key} exact"
            rows = [row async for row in await cache.get_all({"one", "two", "missing"})]
            assert len(rows) == 2 and all(row.value.label == "after" for row in rows)
            # A mismatched evolution binding fails locally; the server still holds all future fields.
            mappings({"label": "renamed"})(OldRecord)
            wrong = serialization.JSONSerializer()
            try:
                wrong.serialize(edited)
                raise AssertionError("incompatible mapping admitted")
            except ValueError:
                pass
            assert storage.request(f"json-evolution {name} check one", "JSON-EVOLUTION") == "check one exact"
            assert await cache.size() == 3
            print(
                f"JSON EVOLUTION {version} {service} PASS: single/bulk/nested/Java readback; "
                "server omits object nulls, array null retained",
                flush=True,
            )
        finally:
            try:
                await cache.destroy()
            finally:
                await session.close()
