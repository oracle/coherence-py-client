# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Exchange binary changes using Java's ordered maps and mapped null."""

from pathlib import Path

from coherence import PofFrame
from coherence import _pof as wire
from coherence import pof


def deltas() -> list[str]:
    path = Path(__file__).parent / "fixtures/pof/MapDeltaFixtures.hex"
    vectors = [bytes.fromhex(line) for line in path.read_text().splitlines()]
    before, added, changed, removed = map(PofFrame, vectors[:4])
    extra = PofFrame(wire.encode("extra"))
    second = PofFrame(wire.encode("second"))
    null = PofFrame(wire.encode(None))
    assert before.map_value(extra) is None and added.map_value(extra) == null
    assert before.insert_map_value(extra, null) == added
    assert added.with_map_value(second, PofFrame(wire.encode(pof.Int64(43)))) == changed
    assert changed.without_map_key(second) == removed
    assert added.without_map_key(extra) == before

    results = []
    for source, target, delta in zip((before, added, changed), (added, changed, removed), vectors[4:], strict=True):
        assert source.apply_delta(delta) == target
        patch = source.extract_delta(target)
        assert patch is not None and source.apply_delta(patch) == target
        assert target.apply_delta(target.extract_delta(source)) == source
        results.append(patch.hex())
    return results
