# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Apply edits and restore Java's original bytes without a Row binding."""

from pathlib import Path

from coherence import PofFrame


def edits() -> tuple[str, str]:
    fixtures = Path(__file__).parent / "fixtures/pof/NestedEditFixtures.hex"
    images = {
        name: PofFrame(bytes.fromhex(data))
        for name, data in (line.split() for line in fixtures.read_text().splitlines())
    }
    before, after = images["before"], images["after"]
    paths: tuple[tuple[int, ...], ...] = ((1, 0), (1, 1, 1, 1), (1, 1, 2, 2), (1, 1, 2, 7))
    updated = before
    for path in paths:
        updated = updated.with_property(path, after.property(path))
    assert updated == after
    restored = updated
    for path in reversed(paths):
        restored = restored.with_property(path, before.property(path))
    assert restored == before
    return updated.data.hex(), restored.data.hex()
