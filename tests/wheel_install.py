# Copyright (c) 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

"""Check an isolated installation before contacting a server."""

import hashlib
import re
import sys
from importlib.metadata import distribution
from pathlib import Path
from zipfile import ZipFile

import coherence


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


def verify_candidate(wheel: Path, root: Path) -> None:
    verify_install(wheel)
    assert not Path.cwd().is_relative_to(root)
    assert not any(Path(entry).resolve().is_relative_to(root) for entry in sys.path)
    # The client already required these distributions before native Extend.
    requirements = distribution("coherence-client").requires or []
    names = {re.split(r"[ (;<>=!~]", req)[0].lower() for req in requirements}
    assert names == {
        "grpcio",
        "jsonpickle",
        "numpy",
        "protobuf",
        "pymitter",
        "pympler",
        "types-protobuf",
        "typing-extensions",
    }, requirements
    src = root / "src"
    sources = {
        file.relative_to(src).as_posix()
        for file in (src / "coherence").rglob("*.py*")
        if file.suffix in (".py", ".pyi")
    }
    with ZipFile(wheel) as package:
        files = {name for name in package.namelist() if name.startswith("coherence/") and not name.endswith("/")}
        assert files == sources, files ^ sources
        for name in files:
            assert (src / name).read_bytes() == package.read(name), name
    print(f"Verified Python {sys.version.split()[0]}, {len(files)} package files and {len(names)} runtime dependencies")


if __name__ == "__main__":
    verify_candidate(Path(sys.argv[1]), Path(sys.argv[2]).resolve())
