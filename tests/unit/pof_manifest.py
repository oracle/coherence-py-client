# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Shared, digest-checked Java POF conformance pack for offline tests."""

import hashlib
import json
from pathlib import Path
from typing import Any

MANIFEST = Path(__file__).resolve().parents[1] / "fixtures" / "pof" / "manifest.json"
_SHA256 = "dfff94c06b9dc453cb5e7ffbdc80435aeb95841a749d1aa83bb58c6ebdda3c19"


def load_manifest(path: Path = MANIFEST) -> dict[str, Any]:
    data = path.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    if digest != _SHA256:
        raise ValueError(f"Unexpected S1 SHA-256 for {path}: {digest} (expected {_SHA256})")
    manifest: dict[str, Any] = json.loads(data)
    assert (manifest["formatVersion"], manifest["revision"]) == (1, "1.1.0")
    return manifest
