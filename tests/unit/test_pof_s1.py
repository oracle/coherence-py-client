# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Offline conformance with oracle/coherence#216. The checked-in Java S1 pack is mandatory."""

import hashlib
import json
import os
from pathlib import Path
from typing import Any

import pytest

from coherence import _pof as pof

_MANIFEST = Path(__file__).resolve().parents[1] / "fixtures" / "pof" / "manifest.json"
_SHA256 = "e34da3f1a87982cd6c6d6d7353791baed09fe8e7cf2709a1e7b6e715157bdc07"


def load_manifest(path: Path) -> dict[str, Any]:
    data = path.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    if digest != _SHA256:
        raise ValueError(f"Unexpected S1 SHA-256 for {path}: {digest} (expected {_SHA256})")
    manifest: dict[str, Any] = json.loads(data)
    assert (manifest["formatVersion"], manifest["revision"]) == (1, "1.0.0")
    return manifest


def _nested(value: Any) -> object:
    if type(value) is int:
        return pof.Int32(value)
    if isinstance(value, list):
        return [_nested(item) for item in value]
    if isinstance(value, dict):
        return {key: _nested(item) for key, item in value.items()}
    return value


def _record(type_id: int, *fields: object, version: int = 0) -> pof.UserType:
    return pof.UserType(type_id, version, tuple(enumerate(fields)))


def writer_input(vector: dict[str, Any]) -> object:
    """Build typed inputs from the Java schema and values, independent of either byte column."""
    kind = vector["type"]
    value = vector["value"]
    if kind in ("null", "Boolean", "String", "Integer", "List", "Map"):
        if vector["id"] == "map-int-string-reversed":
            value = dict(reversed(value.items()))
        return _nested(value)
    if kind == "Short":
        return pof.Int16(value)
    if kind == "Long":
        return pof.Int64(int(value))
    if kind == "Float":
        return pof.Float32(value)
    if kind == "Double":
        return pof.Float64(value)
    if kind == "byte[]":
        return bytes(value)
    if kind == "Binary":
        return pof.Binary(bytes(value))
    if kind == "int[]":
        return pof.Int32Array(tuple(value))

    # Test-only indexed layouts. No application classes or controls are registered by the codec.
    type_id = vector["typeId"]
    identity = _record(52)
    if kind in ("IdentityExtractor", "AlwaysFilter", "Count"):
        return _record(type_id)
    if kind == "MapEventFilter":
        predicate = _record(61) if value["predicate"] == "always" else _record(70, identity, pof.Int32(10))
        return _record(type_id, pof.Int32(value["mask"]), predicate)
    if kind in ("GreaterFilter", "EqualsFilter"):
        return _record(type_id, identity, pof.Int32(value.get("int32", value.get("value"))))
    if kind == "UniversalExtractor":
        return _record(type_id, value["name"])
    if kind == "ExtractorProcessor":
        return _record(type_id, identity)
    if kind == "SafeComparator":
        return _record(type_id, None, pof.Compact(True))
    if kind == "BigDecimalMax":
        return _record(type_id, False, identity)
    if kind == "CompositeKey":
        return _record(type_id, value["tenant"], pof.Int64(int(value["id"])))
    if kind == "Account":
        fields = [value["owner"], pof.Int64(int(value["balance"]))]
        if "currency" in value:
            fields.append(value["currency"])
        return _record(type_id, *fields, version=vector["version"])
    raise AssertionError(f"Unhandled S1 type {kind}")


def test_manifest_pin(tmp_path: Path) -> None:
    path = tmp_path / "manifest.json"
    with pytest.raises(FileNotFoundError):
        load_manifest(path)
    path.write_bytes(_MANIFEST.read_bytes() + b" ")
    with pytest.raises(ValueError, match="Unexpected S1 SHA-256"):
        load_manifest(path)


def test_java_manifest() -> None:
    manifest = load_manifest(_MANIFEST)
    if path := os.getenv("COHERENCE_POF_MANIFEST"):
        assert load_manifest(Path(path)) == manifest
    assert len(manifest["vectors"]) == 49
    assert len(manifest["invalid"]) == 5
    for vector in manifest["vectors"]:
        case = vector["id"]
        expected = writer_input(vector)
        raw = bytes.fromhex(vector["rawHex"])
        framed = bytes.fromhex(vector["framedHex"])
        assert pof.decode_raw(raw) == expected, case
        assert pof.decode(framed) == expected, case
        if vector["canonical"]:
            assert pof.encode_raw(expected) == raw, case
            assert pof.encode(expected) == framed, case
        else:
            assert pof.decode(pof.encode(expected)) == expected, case

    for invalid in manifest["invalid"]:
        error = {"framing": pof.FramingError, "truncated": pof.TruncatedError}[invalid["error"]]
        with pytest.raises(error):
            pof.decode(bytes.fromhex(invalid["framedHex"]))
