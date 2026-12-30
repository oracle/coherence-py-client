# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Exercise the installed distribution against the pinned split-member fixture."""

import argparse
import asyncio
import hashlib
import importlib.util
import sys
import tempfile
from importlib.metadata import distribution
from pathlib import Path
from typing import Any
from uuid import uuid4
from zipfile import ZipFile

import coherence
from coherence import Options, Session, pof
from coherence.serialization import proxy
from tests.aggregate_results import aggregate_results
from tests.bulk_targets import bulk_targets
from tests.empty_reducers import empty_reducers
from tests.empty_selection import empty_selection


def verify_install(wheel: Path) -> None:
    if not __debug__ or sys.prefix == sys.base_prefix:
        raise RuntimeError("Wheel checks require assertions and a virtual environment")
    dist = distribution("coherence-client")
    origin = Path(coherence.__file__).resolve()
    assert origin.is_relative_to(Path(sys.prefix).resolve())
    assert origin == Path(str(dist.locate_file("coherence/__init__.py"))).resolve()
    assert dist.version == coherence.__version__
    with ZipFile(wheel) as package:
        for path in package.namelist():
            if path.startswith("coherence/") and not path.endswith("/"):
                assert Path(str(dist.locate_file(path))).read_bytes() == package.read(path), path
    digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
    print(f"installed {dist.name} {dist.version} sha256={digest} from {origin}", flush=True)


@proxy("qualification.Key")
class Key:
    def __init__(self, identifier: int, tenant: str = "") -> None:
        self.id = identifier
        if tenant:
            self.tenant = tenant

    def __getstate__(self) -> dict[str, int]:
        return {"id": self.id}


async def rejected_writes(session: Session, service: str) -> None:
    cache: Any = await session.get_cache(f"{service}-reject-{uuid4().hex}")
    try:
        await cache.put("first", 7)
        for batch, reason in (({Key(1): 1, Key(1): 2}, "Duplicate JSON bulk key"), ({Key(2, "east"): 3}, "Lossy")):
            try:
                await cache.put_all(batch)
            except ValueError as error:
                assert reason in str(error), error
            else:
                raise AssertionError(f"Accepted unsafe write with {reason}")
        assert await cache.size() == 1 and await cache.get("first") == 7
    finally:
        await cache.release()


async def check(port: str, version: int, fmt: str, verify_json: bool) -> None:
    context = pof.PofContext() if fmt == "pof" else None
    options = Options(address=f"127.0.0.1:{port}", ser_format=fmt, pof_context=context)
    session = await Session.create(options) if version else Session(options)
    try:
        assert session._protocol_version == version and session.format == fmt
        for service in ("pof", "java"):
            # POF works on historical servers. The JSON check requires the
            # published Java fix for empty final results (oracle/coherence#259).
            if fmt == "pof" or verify_json:
                await empty_reducers(session, service)
            await empty_selection(session, service)
            await aggregate_results(session, service)
            await bulk_targets(session, service)
            if fmt == "json":
                await rejected_writes(session, service)
            print(f"verified installed wheel v{version} {fmt} to {service}", flush=True)
    finally:
        await session.close()


def main(wheel: Path, fixtures: Path, classpath: Path, verify_json: bool) -> None:
    verify_install(wheel)
    spec = importlib.util.spec_from_file_location("s2", fixtures / "live/run.py")
    assert spec and spec.loader
    s2 = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(s2)
    with tempfile.TemporaryDirectory() as classes, asyncio.Runner() as runner:
        cp = s2.compile_fixture(classpath.read_text().strip(), classes)
        with s2.cluster(cp) as (_, _, port):
            for version in (0, 1):
                for fmt in ("json", "pof"):
                    runner.run(asyncio.wait_for(check(port, version, fmt, verify_json), 120))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("wheel", type=Path)
    parser.add_argument("fixtures", type=Path)
    parser.add_argument("classpath", type=Path)
    parser.add_argument("--empty-json-reducers", action="store_true", help="Require the published Java #259 fix")
    args = parser.parse_args()
    main(args.wheel, args.fixtures, args.classpath, args.empty_json_reducers)
