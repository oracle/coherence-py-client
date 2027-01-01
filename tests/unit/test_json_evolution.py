# Copyright (c) 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

import json
from decimal import Decimal
from typing import Any, Iterator
from unittest.mock import patch

import jsonpickle
import pytest

from coherence import serialization
from coherence.serialization import JsonEvolvable, JSONSerializer, mappings, proxy


class Old(JsonEvolvable):
    name: str
    child: Any
    optional: Any
    future: Any
    json_fields = ("name", "child", "optional")


class Child(JsonEvolvable):
    value: int
    __slots__ = ("value",)
    json_fields = ("value",)


@pytest.fixture
def codec() -> Iterator[JSONSerializer]:
    with (
        patch.dict(serialization._type_to_alias),
        patch.dict(serialization._alias_to_type),
        patch.dict(serialization._attribute_mappings),
        patch.dict(serialization._attribute_mappings_rev),
    ):
        proxy("example.Model")(Old)
        proxy("example.Child")(Child)
        mappings({"name": "displayName"})(Old)
        yield JSONSerializer()


FRAME = (
    b'\x15{"@class":"example.Model","displayName":"before",'
    b'"child":{"@class":"example.Child","value":2,"later":[null,{"fraction":1.234567890123456789}]},'
    b'"future":{"n":9007199254740993,"f":-0.0001234567890123456789,'
    b'"big":{"@class":"math.BigInt","value":"123456789012345678901"}},'
    b'"_unknown":7,"optional":null,"@version":4,"character":"\\u0061","text":"\xc3\xa9"}'
)


def test_owned_future_fields_and_nested_edits(codec: JSONSerializer) -> None:
    value: Any = codec.deserialize(FRAME)
    assert isinstance(value, Old) and isinstance(value.child, Child)
    assert value.optional is None and not hasattr(value, "future")
    edited = value.with_changes(name="after", child=value.child.with_changes(value=3))
    frame = codec.serialize(edited)
    assert b"1.234567890123456789" in frame
    assert b"-0.0001234567890123456789" in frame
    assert b'"character": "\\u0061"' in frame
    assert b'"text": "\xc3\xa9"' in frame
    before, after = (json.loads(f[1:], parse_float=Decimal) for f in (FRAME, frame))
    before["displayName"] = "after"
    before["child"]["value"] = 3
    assert before == after
    assert codec.deserialize(codec.serialize(value)).name == "before"
    assert value.child.value == 2


def test_missing_null_removal_and_fresh_values(codec: JSONSerializer) -> None:
    value: Any = codec.deserialize(b'\x15{"@class":"example.Model","new":null}')
    assert not hasattr(value, "optional")
    edited = value.with_changes(optional=None)
    assert json.loads(codec.serialize(edited)[1:])["optional"] is None
    removed = edited.without_fields("optional")
    assert json.loads(codec.serialize(removed)[1:]) == {"@class": "example.Model", "new": None}
    fresh = Old()
    fresh.name = "new"
    assert json.loads(codec.serialize(fresh)[1:]) == {"@class": "example.Model", "displayName": "new"}
    with pytest.raises(ValueError, match="declared"):
        value.with_changes(new=4)
    with pytest.raises(ValueError, match="declared"):
        value.without_fields("new")


def test_alias_mapping_snapshots_and_migration(codec: JSONSerializer) -> None:
    value: Any = codec.deserialize(FRAME)
    mappings({"name": "renamed"})(Old)
    assert b'"displayName"' in codec.serialize(value)
    with pytest.raises(ValueError, match="different"):
        JSONSerializer().serialize(value)
    proxy("example.NewModel")(Old)
    with pytest.raises(ValueError, match="different"):
        JSONSerializer().serialize(value)


def test_unknown_alias_does_not_run_handlers(codec: JSONSerializer) -> None:
    class Explode(jsonpickle.handlers.BaseHandler):
        def restore(self, value: Any) -> Any:
            raise AssertionError("unknown property must remain opaque")

    class Future:
        pass

    proxy("example.Future")(Future)
    jsonpickle.handlers.register(Future, Explode)
    try:
        local = JSONSerializer()
        value: Any = local.deserialize(
            b'\x15{"@class":"example.Model","future":{"@class":"example.Future","amount":1.234567890123456789}}'
        )
        assert b"1.234567890123456789" in local.serialize(value.with_changes(name="safe"))
    finally:
        jsonpickle.handlers.unregister(Future)


def test_ordinary_readers_keep_existing_contract(codec: JSONSerializer) -> None:
    ordinary = b'\x15{"n":9007199254740993,"f":1.234567890123456789,"null":null}'
    value: Any = codec.deserialize(ordinary)
    assert type(value["n"]) is int and type(value["f"]) is float and value["null"] is None
    assert codec.deserialize(b'\x15{"@class":"unknown.Type","value":"data"}') == {
        "@class": "unknown.Type",
        "value": "data",
    }


@pytest.mark.parametrize(
    "frame",
    [
        b'\x15{"@class":"example.Model","future":1,"future":2}',
        b'\x15{"@class":"example.Model","future":{"x":1,"x":2}}',
        b'\x15{"@class":"example.Model","@class":"opaque.Other"}',
        b'\x15{"@class":"example.Model","future":NaN}',
        b'\x15{"@class":"example.Model","future":Infinity}',
        b'\x15{"@class":"example.Model","future":"\\ud800"}',
        b'\x15{"@class":"example.Model","future":{"py/object":"application.Type"}}',
        b'\x15{"@class":"example.Model","future":01}',
    ],
)
def test_malformed_or_unsupported_fields(codec: JSONSerializer, frame: bytes) -> None:
    with pytest.raises((ValueError, UnicodeError)):
        codec.deserialize(frame)


def test_limits_apply_to_unknown_and_combined_values(codec: JSONSerializer) -> None:
    from coherence import _json_evolution as evolution

    with patch.object(evolution, "_MAX_DEPTH", 3):
        with pytest.raises(ValueError, match="nesting"):
            codec.deserialize(b'\x15{"@class":"example.Model","future":[[[[1]]]]}')
    with patch.object(evolution, "_MAX_VALUES", 4):
        with pytest.raises(ValueError, match="value"):
            codec.deserialize(b'\x15{"@class":"example.Model","future":[1,2,3]}')
    value: Any = codec.deserialize(FRAME)
    with patch.object(evolution, "_MAX_BYTES", len(FRAME)):
        with pytest.raises(ValueError, match="byte"):
            codec.serialize(value.with_changes(name="x" * len(FRAME)))


def test_key_contract_is_not_evolution(codec: JSONSerializer) -> None:
    value: Any = codec.deserialize(FRAME)
    for key in (value, {"nested": value}, [value]):
        with pytest.raises(TypeError, match="cache key"):
            codec.serialize_key(key)
    with pytest.raises(TypeError, match="cache key"):
        codec.deserialize_key(FRAME)
    assert codec.serialize_keys(["a", 1, True]) == [b'\x15"a"', b"\x151", b"\x15true"]


def test_schema_limited_slots_preserve_future(codec: JSONSerializer) -> None:
    value: Any = codec.deserialize(b'\x15{"@class":"example.Child","value":2,"new":{"x":null}}')
    assert not hasattr(value, "__dict__")
    assert json.loads(codec.serialize(value.with_changes(value=3))[1:]) == {
        "@class": "example.Child",
        "value": 3,
        "new": {"x": None},
    }


@pytest.mark.parametrize("hook", ["__getstate__", "__setstate__", "__reduce__", "__reduce_ex__"])
def test_custom_state_rejected(codec: JSONSerializer, hook: str) -> None:
    cls = type("Unsafe", (JsonEvolvable,), {hook: lambda *a: None})
    proxy("example.Unsafe")(cls)
    with pytest.raises(TypeError, match="state hooks"):
        JSONSerializer()


def test_custom_handler_rejected_even_after_snapshot(codec: JSONSerializer) -> None:
    class Handler(jsonpickle.handlers.BaseHandler):
        pass

    value: Any = codec.deserialize(FRAME)
    jsonpickle.handlers.register(Old, Handler)
    try:
        with pytest.raises(TypeError, match="handlers"):
            codec.serialize(value)
        with pytest.raises(TypeError, match="handlers"):
            codec.deserialize(FRAME)
    finally:
        jsonpickle.handlers.unregister(Old)


@pytest.mark.parametrize("fields", [["name"], ("name", "name"), ("_private",), ("@version",)])
def test_invalid_schema(codec: JSONSerializer, fields: Any) -> None:
    cls = type("Invalid", (JsonEvolvable,), {"json_fields": fields})
    proxy("example.Invalid")(cls)
    with pytest.raises(ValueError, match="json_fields"):
        JSONSerializer()


def test_collisions_undeclared_attributes_and_cycles(codec: JSONSerializer) -> None:
    value: Any = codec.deserialize(FRAME)
    value.future = 3
    with pytest.raises(ValueError, match="Undeclared"):
        codec.serialize(value)
    del value.future
    value.child = value
    with pytest.raises(ValueError, match="Cyclic"):
        codec.serialize(value)
    cyclic: list[Any] = []
    cyclic.append(cyclic)
    value.child = cyclic
    with pytest.raises(ValueError, match="Cyclic"):
        codec.serialize(value)
    mappings({"name": "same", "child": "same"})(Old)
    with pytest.raises(ValueError, match="Colliding"):
        JSONSerializer()


def test_opaque_parent_is_not_an_evolution_registration(codec: JSONSerializer) -> None:
    frame = b'\x15{"@class":"unknown.Parent","child":{"@class":"example.Child","value":1}}'
    value: Any = codec.deserialize(frame)
    assert value == {"@class": "unknown.Parent", "child": {"@class": "example.Child", "value": 1}}
    assert isinstance(value["child"], dict)


def test_class_defaults_descriptors_and_unregistered_models(codec: JSONSerializer) -> None:
    for default in (None, 3, property(lambda _: 3)):
        cls = type("WithDefault", (JsonEvolvable,), {"json_fields": ("name",), "name": default})
        with patch.dict(serialization._type_to_alias), patch.dict(serialization._alias_to_type):
            proxy("example.Default")(cls)
            with pytest.raises(TypeError, match="stored attributes"):
                JSONSerializer()

    class Unregistered(JsonEvolvable):
        pass

    with pytest.raises(TypeError, match="Register"):
        codec.serialize(Unregistered())


def test_known_application_codec_and_nested_container(codec: JSONSerializer) -> None:
    calls = []

    class Known:
        pass

    class Handler(jsonpickle.handlers.BaseHandler):
        def flatten(self, obj: Any, data: Any) -> Any:
            calls.append(obj)
            return {"encoded": 42}

    jsonpickle.handlers.register(Known, Handler)
    try:
        value: Any = codec.deserialize(FRAME)
        edited = value.with_changes(optional=Known())
        frame = codec.serialize({"values": [edited, value]})
        assert len(calls) == 1
        assert json.loads(frame[1:])["values"][0]["optional"] == {"encoded": 42}
        decoded: Any = codec.deserialize(frame)
        assert isinstance(decoded["values"][0], Old)
        assert decoded["values"][0].optional == {"encoded": 42}
    finally:
        jsonpickle.handlers.unregister(Known)


def test_read_failure_and_write_failure_do_not_poison_reuse(codec: JSONSerializer) -> None:
    with pytest.raises(ValueError):
        codec.deserialize(b'\x15{"@class":"example.Model","future":NaN}')
    value: Any = codec.deserialize(FRAME)
    value.child = value
    with pytest.raises(ValueError):
        codec.serialize(value)
    good: Any = codec.deserialize(FRAME)
    assert codec.deserialize(codec.serialize(good.with_changes(name="reused"))).name == "reused"


def test_dataclass_required_fields_and_constructor_bypass(codec: JSONSerializer) -> None:
    from dataclasses import dataclass

    @dataclass(slots=True)
    class Model(JsonEvolvable):
        name: str
        json_fields = ("name",)

        def __post_init__(self) -> None:
            raise AssertionError("constructor should not run on decode")

    proxy("example.Dataclass")(Model)
    local = JSONSerializer()
    value: Model = local.deserialize(b'\x15{"@class":"example.Dataclass","name":"old","future":null}')
    assert value.name == "old"
    assert json.loads(local.serialize(value.with_changes(name="new"))[1:]) == {
        "@class": "example.Dataclass",
        "name": "new",
        "future": None,
    }


def test_combined_known_and_unknown_value_budget(codec: JSONSerializer) -> None:
    from coherence import _json_evolution as evolution

    with patch.object(evolution, "_MAX_VALUES", 6):
        value: Old = codec.deserialize(b'\x15{"@class":"example.Model","future":[1,2,3]}')
        with pytest.raises(ValueError, match="value"):
            codec.serialize(value.with_changes(name="too many"))


def test_final_encoded_evolution_key_is_rejected_without_callbacks(codec: JSONSerializer) -> None:
    key = {"@class": "example.Model", "displayName": "key"}
    with pytest.raises(TypeError, match="cache key"):
        codec.serialize_key(key)
    with pytest.raises(TypeError, match="cache key"):
        codec.serialize_key({"nested": key})


@pytest.mark.parametrize("alias", [None, "", 7])
def test_invalid_alias_is_rejected(codec: JSONSerializer, alias: Any) -> None:
    proxy(alias)(Old)
    with pytest.raises(ValueError, match="alias"):
        JSONSerializer()


def test_ordinary_serializer_overrides_still_apply_to_keys() -> None:
    class Custom(JSONSerializer):
        def serialize(self, obj: object) -> bytes:
            return b'\x15"custom"'

        def deserialize(self, value: bytes) -> Any:
            return "custom"

    codec = Custom()
    assert codec.serialize_key("original") == b'\x15"custom"'
    assert codec.deserialize_key(b'\x15"original"') == "custom"
