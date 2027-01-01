# Copyright (c) 2027, Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.
"""Daemonless integration fixture build and owned rootless Podman test runs.

Run with ``python -m tests.podman --help`` from the repository root.
"""

import argparse
import asyncio
import hashlib
import json
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import uuid
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
JAVA = ROOT / "tests/java"
LABEL = "com.oracle.coherence.python.podman-test"
NS = {"m": "http://maven.apache.org/POM/4.0.0"}


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def save(path: Path, value: Any) -> None:
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")


def command(
    args: list[str],
    *,
    log: Path | None = None,
    timeout: float = 1200,
    env: dict[str, str] | None = None,
    check: bool = True,
) -> str:
    """Bound the entire owned process group, including Maven/pytest children."""
    output = log.open("w") if log else subprocess.PIPE
    process = subprocess.Popen(
        args, cwd=ROOT, env=env, stdout=output, stderr=subprocess.STDOUT, text=True, start_new_session=True
    )
    try:
        result, _ = process.communicate(timeout=timeout)
        if check and process.returncode:
            raise RuntimeError(f"{args[0]} exited {process.returncode}; see {log or result}")
        return result or ""
    except BaseException:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGTERM)
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=10)
        raise
    finally:
        if log:
            output.close()  # type: ignore[union-attr]


def podman(*args: str, **kwargs: Any) -> str:
    return command(["podman", *args], **kwargs)


def preflight() -> dict[str, Any]:
    if platform.system() != "Linux" or os.geteuid() == 0:
        raise ValueError("Run on Linux as an ordinary user, not sudo/root or a remote Podman client")
    info = json.loads(podman("info", "--format=json"))
    if not info["host"]["security"]["rootless"] or info["host"].get("serviceIsRemote", False):
        raise ValueError("This runner requires rootless Podman")
    return {
        "os_release": Path("/etc/os-release").read_text(),
        "uname": list(platform.uname()),
        "uid": os.getuid(),
        "podman": info,
    }


def fixture_files() -> dict[str, str]:
    return {
        str(p.relative_to(ROOT)): digest(p) for p in sorted(JAVA.rglob("*")) if p.is_file() and "target" not in p.parts
    }


def launch_arguments(member: str, profiles: str, secure: bool) -> list[str]:
    """Read the existing declarative fixture settings; no Jib goal/plugin is run."""
    root = ET.parse(JAVA / "pom.xml").getroot()
    props = {node.tag.split("}")[-1]: node.text or "" for node in root.findall("m:properties/*", NS)}
    selected = set(profiles.split(",")) | ({"secure"} if secure else set())
    for profile in root.findall("m:profiles/m:profile", NS):
        if profile.findtext("m:id", namespaces=NS) in selected:
            for node in profile.findall("m:properties/*", NS):
                props[node.tag.split("}")[-1]] = node.text or ""
    matches = [p for p in root.findall("m:profiles/m:profile", NS) if p.findtext("m:id", namespaces=NS) == member]
    container = matches[0].find("m:build/m:plugins/m:plugin/m:configuration/m:container", NS)
    if container is None:
        raise ValueError(f"Missing launch settings for {member}")
    flags = [n.text or "" for n in container.findall("m:jvmFlags/m:jvmFlag", NS)]
    flags = [re.sub(r"\$\{([^}]+)}", lambda m: props[m[1]], flag) for flag in flags]
    main = container.findtext("m:mainClass", namespaces=NS)
    if not main or any("${" in flag for flag in flags):
        raise ValueError("Unresolved fixture launch settings")
    return flags + ["-cp", "/app/lib/*", main]


def build(args: argparse.Namespace) -> None:
    if args.profiles not in ("jakarta,-javax", "javax,-jakarta"):
        raise ValueError("Choose jakarta,-javax or javax,-jakarta; TLS profiles are applied per run")
    directory = args.output.resolve()
    directory.mkdir(parents=True, exist_ok=False)
    save(directory / "environment.json", preflight())
    before = fixture_files()
    mvn = ["mvn", "-B", "-f", str(JAVA), f"-Dcoherence.version={args.version}", f"-P{args.profiles}", "-DskipTests"]
    command(
        mvn + ["clean", "package", "dependency:copy-dependencies", "-DincludeScope=runtime"],
        log=directory / "maven.log",
    )
    if fixture_files() != before:
        raise ValueError("Java fixture sources changed during the build")
    context = directory / "context"
    lib = context / "lib"
    lib.mkdir(parents=True)
    target = JAVA / "coherence-python-test/target"
    jars = [target / "coherence-python-test-1.0.0.jar", *sorted((target / "dependency").glob("*.jar"))]
    if len(jars) < 2:
        raise ValueError("No runtime dependency JARs were produced")
    for jar in jars:
        shutil.copy2(jar, lib / jar.name)
    podman("pull", args.base_image, log=directory / "pull.log")
    base = json.loads(podman("image", "inspect", args.base_image))[0]
    base_id = base["Id"]
    (context / "Containerfile").write_text(f'FROM {base_id}\nCOPY lib/ /app/lib/\nENTRYPOINT ["/usr/bin/java"]\n')
    tag = f"localhost/coherence-python-test:{uuid.uuid4().hex}"
    podman("build", "--pull=never", "--format=oci", "-t", tag, str(context), log=directory / "image-build.log")
    image = json.loads(podman("image", "inspect", tag))[0]
    manifest = {
        "schema": 1,
        "version": args.version,
        "profiles": args.profiles,
        "image": image["Id"],
        "tag": tag,
        "base": base,
        "fixture_sources": before,
        "jars": {p.name: digest(p) for p in sorted(lib.iterdir())},
        "launch": {
            mode: {member: launch_arguments(member, args.profiles, mode == "mtls") for member in ("member1", "member2")}
            for mode in ("plaintext", "mtls")
        },
    }
    save(directory / "manifest.json", manifest)
    print(directory / "manifest.json", flush=True)


def load_manifest(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text())
    if data["schema"] != 1 or data["fixture_sources"] != fixture_files():
        raise ValueError("Build manifest does not match these Java fixtures; rebuild")
    for name, expected in data["jars"].items():
        if Path(name).name != name or digest(path.parent / "context/lib" / name) != expected:
            raise ValueError("Build JAR identity mismatch")
    image = json.loads(podman("image", "inspect", data["image"]))[0]
    if image["Id"] != data["image"]:
        raise ValueError("Built image is unavailable or changed")
    return data


class Cluster:
    """Own only uniquely labelled containers/networks created by this run."""

    def __init__(self, directory: Path, manifest: dict[str, Any], mode: str, discovery: bool = False):
        self.directory = directory
        self.manifest = manifest
        self.mode = mode
        self.discovery = discovery
        self.owner = "py-test-" + uuid.uuid4().hex
        self.containers: list[str] = []
        self.network: str | None = None
        self.cleanup: list[dict[str, Any]] = []

    def start(self, certs: Path) -> None:
        if not self.discovery:
            self.network = self.owner
            podman("network", "create", "--label", f"{LABEL}={self.owner}", self.network)
        for number in range(1, 2 if self.discovery else 3):
            name = f"{self.owner}-{number}"
            # Record intent before dispatch so an interrupted create can still be cleaned up.
            self.containers.append(name)
            argv = [
                "create",
                "--name",
                name,
                "--label",
                f"{LABEL}={self.owner}",
                "--hostname",
                f"server{number}",
                "--log-driver=k8s-file",
                "--memory=3g",
                "--pids-limit=2048",
            ]
            if self.discovery:
                argv += ["--network=host"]
            else:
                argv += ["--network", self.owner, "--network-alias", f"server{number}"]
                ports = (1408, 30000, 9612, 8080) if number == 1 else (9613,)
                for port in ports:
                    argv += ["-p", f"127.0.0.1:{port}:{port}"]
            if self.mode == "mtls":
                argv += ["-v", f"{certs}:/certs:ro,z"]
            flags = list(self.manifest["launch"][self.mode][f"member{number}"])
            if self.discovery:
                flags = ["-Dcoherence.wka=127.0.0.1" if f.startswith("-Dcoherence.wka=") else f for f in flags]
                # Match the stock NameService suite: no fixture HTTP server on host networking.
                flags[-1] = "com.tangosol.net.DefaultCacheServer"
                flags = [
                    f"-Dcoherence.cluster={self.owner}" if f.startswith("-Dcoherence.cluster=") else f for f in flags
                ]
                flags = [
                    f
                    for f in flags
                    if not f.startswith(("-Dcoherence.management.http=", "-Dcoherence.metrics.http.enabled="))
                ]
                flags[:0] = [
                    "-Dcoherence.localhost=127.0.0.1",
                    "-Dcoherence.grpc.server.address=127.0.0.1",
                    "-Dcoherence.management.http=none",
                    "-Dcoherence.metrics.http.enabled=false",
                ]
            podman(*argv, self.manifest["image"], *flags, log=self.directory / f"{number}-create.log")
            podman("start", name, log=self.directory / f"{number}-start.log")

    def close(self) -> None:
        failures = []
        for name in reversed(self.containers):
            try:
                exists = podman("ps", "-aq", "--filter", f"name=^{name}$").strip()
                if not exists:
                    continue
                state = json.loads(podman("inspect", name))[0]
                if state["Config"]["Labels"].get(LABEL) != self.owner:
                    raise RuntimeError("Refusing to remove a container owned by another run")
                save(self.directory / f"{name}-before-stop.json", state)
                podman("stop", "--time=30", name, timeout=60)
                stopped = json.loads(podman("inspect", name))[0]
                save(self.directory / f"{name}-stopped.json", stopped)
                self.cleanup.append({"name": name, "exit_code": stopped["State"]["ExitCode"]})
                podman("logs", name, log=self.directory / f"{name}-server.log", check=False)
                podman("rm", name)
                if stopped["State"]["ExitCode"] not in (0, 143):
                    failures.append(f"Unexpected container exit for {name}: " + str(stopped["State"]["ExitCode"]))
                if podman("ps", "-aq", "--filter", f"name=^{name}$").strip():
                    raise RuntimeError(f"Container remains: {name}")
            except Exception as error:
                failures.append(str(error))
        if self.network:
            try:
                networks = json.loads(
                    podman("network", "ls", "--filter", f"label={LABEL}={self.owner}", "--format=json")
                )
                if networks:
                    podman("network", "rm", self.network)
                if json.loads(podman("network", "ls", "--filter", f"label={LABEL}={self.owner}", "--format=json")):
                    raise RuntimeError("Owned network remains")
            except Exception as error:
                failures.append(str(error))
        save(self.directory / "cleanup.json", {"containers": self.cleanup, "failures": failures})
        if failures:
            raise RuntimeError("; ".join(failures))


async def discovered_proxy(expected_cluster: str) -> str:
    from coherence.nslookup import AsyncNSLookup

    # Read-only startup polling. Do not use the resolver's localhost fallback as proof.
    while True:
        lookup = AsyncNSLookup("127.0.0.1", 7574)
        try:
            async with asyncio.timeout(3):
                await lookup.connect(("127.0.0.1", 7574))
                info = await lookup.discover_cluster_info()
            if info.cluster_name != expected_cluster:
                raise RuntimeError(f"NameService belongs to another cluster: {info.cluster_name}")
            if info.grpc_proxy_endpoints:
                if info.grpc_proxy_endpoints != ["127.0.0.1", "1408"]:
                    raise RuntimeError(f"Unexpected advertised proxy: {info.grpc_proxy_endpoints}")
                print(
                    json.dumps(
                        {"nameservice_cluster": info.cluster_name, "advertised_proxy": info.grpc_proxy_endpoints}
                    ),
                    flush=True,
                )
                return "127.0.0.1:1408"
        except (OSError, TimeoutError):
            pass  # The owned member may not have opened or registered its service yet.
        finally:
            if getattr(lookup, "writer", None) is not None:
                try:
                    await asyncio.wait_for(lookup.close(), timeout=3)
                except (OSError, TimeoutError):
                    # A reset during startup can surface again from wait_closed().
                    # Only a successful owned-cluster lookup above admits a session.
                    pass
        await asyncio.sleep(0.25)


async def ready(expected_cluster: str | None = None) -> None:
    from coherence import Session
    from tests import session_options

    # Only this startup probe opts into readiness; test/product defaults are unchanged.
    async with asyncio.timeout(180):
        options = session_options(180)
        expected_address = None
        if options.address.startswith("coherence:///"):
            if not expected_cluster:
                raise ValueError("Discovery readiness requires the owned cluster name")
            expected_address = await discovered_proxy(expected_cluster)
        session = await Session.create(options)
        try:
            if expected_address and session.options.address != expected_address:
                raise RuntimeError("NameService resolution fell back or returned an unexpected proxy")
            cache = await session.get_cache("podman-readiness")
            if not await cache.is_ready():
                raise RuntimeError("Cache service is not ready")
            await cache.size()
            print(f"service-ready protocol={session._protocol_version}", flush=True)
        finally:
            await session.close()


@contextmanager
def finish_cleanup() -> Iterator[None]:
    """Defer stop signals through cleanup, then stop before admitting another phase."""
    pending = []
    previous = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}

    def defer(signum: int, frame: Any) -> None:
        pending.append(signum)

    for sig in previous:
        signal.signal(sig, defer)
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
        if pending:
            raise KeyboardInterrupt(f"signal {pending[0]} received during cleanup")


def run(args: argparse.Namespace) -> None:
    directory = args.output.resolve()
    if any(ch.isspace() for ch in str(directory)):
        raise ValueError("The existing certificate fixture requires an output path without whitespace")
    directory.mkdir(parents=True, exist_ok=False)
    save(directory / "environment.json", preflight())
    manifest = load_manifest(args.manifest.resolve())
    shutil.copy2(args.manifest, directory / "manifest.json")
    sources = [
        ROOT / "Makefile",
        ROOT / "pyproject.toml",
        *sorted((ROOT / "src").rglob("*.py")),
        *sorted((ROOT / "tests").rglob("*.py")),
        ROOT / "tests/scripts/keys.sh",
    ]
    save(directory / "source-sha256.json", {str(p.relative_to(ROOT)): digest(p) for p in sources})
    certs = directory / "certs"
    command(["bash", "tests/scripts/keys.sh", str(certs)], log=directory / "certs.log")
    for mode in ("plaintext", "mtls"):
        phases = (False, True) if args.discovery else (False,)
        for discovery in phases:
            phase = directory / (mode + ("-discovery" if discovery else ""))
            phase.mkdir()
            cluster = Cluster(phase, manifest, mode, discovery)
            env = dict(os.environ)
            for name in (
                "RUN_SECURE",
                "COHERENCE_TLS_CERTS_PATH",
                "COHERENCE_TLS_CLIENT_CERT",
                "COHERENCE_TLS_CLIENT_KEY",
                "COHERENCE_IGNORE_INVALID_CERTS",
            ):
                env.pop(name, None)
            env["COHERENCE_SERVER_ADDRESS"] = "coherence:///127.0.0.1:7574" if discovery else "localhost:1408"
            env["COHERENCE_CLIENT_REQUEST_TIMEOUT"] = "180.0"
            if mode == "mtls":
                env.update(
                    RUN_SECURE="true",
                    COHERENCE_TLS_CERTS_PATH=str(certs / "guardians-ca.crt"),
                    COHERENCE_TLS_CLIENT_CERT=str(certs / "star-lord.crt"),
                    COHERENCE_TLS_CLIENT_KEY=str(certs / "star-lord.pem"),
                )
            result: dict[str, Any] = {"mode": mode, "discovery": discovery, "passed": False}
            try:
                cluster.start(certs)
                probe = [sys.executable, "-m", "tests.podman", "ready"]
                if discovery:
                    probe += ["--cluster", cluster.owner]
                command(probe, env=env, log=phase / "ready.log", timeout=200)
                target = "test-nslookup" if discovery else args.target
                command(["make", target], env=env, log=phase / "tests.log", timeout=args.timeout)
                result["passed"] = True
            finally:
                try:
                    with finish_cleanup():
                        cluster.close()
                except BaseException:
                    result["passed"] = False
                    raise
                finally:
                    save(phase / "result.json", result)
    save(
        directory / "result.json",
        {"passed": True, "version": manifest["version"], "image": manifest["image"], "discovery": args.discovery},
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    builder = commands.add_parser("build")
    builder.add_argument("--version", required=True)
    builder.add_argument("--base-image", required=True)
    builder.add_argument("--profiles", default="jakarta,-javax")
    builder.add_argument("--output", type=Path, required=True)
    runner = commands.add_parser("run")
    runner.add_argument("--manifest", type=Path, required=True)
    runner.add_argument("--output", type=Path, required=True)
    runner.add_argument("--target", choices=("test", "test-with-ai"), default="test-with-ai")
    runner.add_argument("--discovery", action="store_true")
    runner.add_argument("--timeout", type=float, default=1800)
    commands.add_parser("ready").add_argument("--cluster")
    args = parser.parse_args()

    def interrupted(signum: int, frame: Any) -> None:
        raise KeyboardInterrupt(f"signal {signum}")

    signal.signal(signal.SIGTERM, interrupted)
    if args.action == "build":
        build(args)
    elif args.action == "run":
        run(args)
    else:
        asyncio.run(ready(args.cluster))


if __name__ == "__main__":
    main()
