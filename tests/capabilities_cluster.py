# Copyright (c) 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.
"""Owned split cluster for the explicit CacheService 4 qualification runner."""

import asyncio
import hashlib
import json
import os
import re
import shutil
import socket
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent / "fixtures/capabilities"
JDK = Path(os.environ["JAVA_HOME"])


def require(ok: Any, message: str = "assertion") -> None:
    if not ok:
        raise AssertionError(message)


def sha(path: Any) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def ports() -> tuple[int, ...]:
    for _ in range(20):
        try:
            return one_ports()
        except OSError:
            pass
    raise RuntimeError("No free TCP/UDP cluster port pair")


ROLES = ("storage-a", "storage-b", "proxy")


def save(p: Path, v: Any) -> None:
    with p.open("x") as f:
        json.dump(v, f, indent=2)
        f.write("\n")


def one_ports() -> tuple[int, ...]:
    held = []
    try:
        for _ in range(3):
            s = socket.socket()
            held.append(s)
            s.bind(("127.0.0.1", 0))
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as u:
            u.bind(held[0].getsockname())
            return tuple(s.getsockname()[1] for s in held)
    finally:
        for s in held:
            s.close()


def scan(path: Path, profile: Any, role: str, classes: Path) -> Any:
    actual = {}
    for line in path.read_text().splitlines():
        m = re.search(r"\[class,load\s*\] (\S+) source: file:(.*)$", line)
        if not m:
            continue
        name = m[1].replace(".", "/") + ".class"
        if name == "CapabilityPeer.class":
            require(Path(m[2]) == classes, "helper load path")
            actual[name] = m[2]
        elif name in profile["classes"]:
            require(m[2] == profile["classes"][name]["provider"], "misloaded " + name)
            actual[name] = m[2]
    required = {"CapabilityPeer", "PartitionedService", "PartitionedCache", "ServiceMemberSet", "QueryPageAggregator"}
    if role == "proxy":
        required |= {
            "NamedCacheProxyProtocol",
            "CacheCapabilities",
            "GuardedCacheRequest",
            "CacheCapabilitiesRequest",
            "CacheCapabilitiesResponse",
            "QueryPageRegistry",
        }
    require(
        required <= {Path(n).stem for n in actual},
        "missing actual role loads " + role + " " + str(required - {Path(n).stem for n in actual}),
    )
    return actual


class Cluster:
    def __init__(self, target: Path, profile: Any) -> None:
        self.out = target
        self.profile = profile
        self.procs: dict[str, Any] = {}
        self.meta: dict[str, Any] = {}
        self.baseline: dict[Any, Any] = {}
        self.classes = target / "helper"
        self.classes.mkdir()
        self.env = dict(PATH="/usr/bin:/bin", JAVA_HOME=str(JDK), HOME=str(target), LANG="en_US.UTF-8")
        self.jars = os.pathsep.join(profile["cp"])
        self.cluster = "py601-" + uuid.uuid4().hex
        self.inventory = {k: [(v["provider"], v["entry"], v["sha256"])] for k, v in profile["classes"].items()}
        self.inventory.update(
            {k: [(e["provider"], e["entry"], e["sha256"]) for e in rows] for k, rows in profile["resources"].items()}
        )
        (target / "inventory.txt").write_text("\n".join(self.inventory) + "\n")

    async def command(self, label: str, args: list[str]) -> str:
        proc = await asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, cwd=self.out, env=self.env
        )
        try:
            data, _ = await asyncio.wait_for(proc.communicate(), 60)
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
        (self.out / (label + ".log")).write_bytes(data)
        require(proc.returncode == 0, label)
        return data.decode()

    async def start(self) -> None:
        java, javac = map(str, [JDK / "bin/java", JDK / "bin/javac"])
        for exe in (java, javac):
            v = await self.command(Path(exe).name, [exe, "-version"])
            require(re.search(r'(?:version "|javac )21[."]', v), "actual JDK")
        await self.command(
            "compile",
            [javac, "-proc:none", "-cp", self.jars, "-d", str(self.classes), str(ROOT / "CapabilityPeer.java")],
        )
        for f in ("pof266.xml", "cache266.xml"):
            shutil.copyfile(ROOT / f, self.classes / f)
        self.inputs = {str(p): sha(p) for p in self.classes.iterdir()}
        require(
            {Path(p).name for p in self.inputs} == {"CapabilityPeer.class", "pof266.xml", "cache266.xml"},
            "helper files",
        )
        save(self.out / "helpers.json", self.inputs)
        port, self.grpc, ns = ports()
        for role in ROLES:
            storage = role != "proxy"
            args = [
                java,
                "-Xmx384m",
                "-XX:ActiveProcessorCount=2",
                f"-Xlog:class+load=info:file={role}.classes:uptime,level,tags:filecount=0",
                "-Djava.net.preferIPv4Stack=true",
                "-Dcoherence.management=none",
                "-Dcoherence.log.level=2",
                "-Dcoherence.cluster=" + self.cluster,
                f"-Dcoherence.clusterport={port}",
                f"-Dcoherence.nameservice.port={ns}",
                "-Dcoherence.localhost=127.0.0.1",
                "-Dcoherence.wka=127.0.0.1",
                "-Dcoherence.ttl=0",
                "-Dcoherence.member=" + role,
                "-Dcoherence.role=" + role,
                "-Dcoherence.distributed.localstorage=" + str(storage).lower(),
                "-Dcoherence.grpc.enabled=" + str(not storage).lower(),
                "-Dcoherence.grpc.server.address=127.0.0.1",
                f"-Dcoherence.grpc.server.port={self.grpc}",
                "-Dcoherence.pof.config=pof266.xml",
                "-Dcoherence.cacheconfig=cache266.xml",
                "-cp",
                str(self.classes) + os.pathsep + self.jars,
                "CapabilityPeer",
            ]
            save(self.out / (role + ".args.json"), args)
            p = await asyncio.create_subprocess_exec(
                *args,
                cwd=self.out,
                env=self.env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                limit=1024**2,
            )
            self.procs[role] = p
            observed: dict[str, list[Any]] = {k: [] for k in self.inventory}
            async with asyncio.timeout(105):
                while True:
                    row = await self.read(role)
                    if row[0] == "READY":
                        break
                    label, k, jar, entry, digest = row
                    require(label == "ORIGIN", "startup")
                    observed[k].append((jar, entry, digest))
            require(self.inventory == observed and row[1] == role and len(row) == 5, "loader inventory")
            self.meta[role] = (int(row[2]), row[3], row[4])
        require(all(len(set(col)) == 3 for col in zip(*self.meta.values())), "member identities")
        for store in ("java", "pof"):
            await self.witness("bootstrap", store + "-py601-bootstrap")

    async def read(self, role: str) -> list[str]:
        with (self.out / (role + ".log")).open("ab") as f:
            while True:
                b = await self.procs[role].stdout.readline()
                require(b, "member EOF " + role)
                f.write(b)
                if b.startswith(b"PY601\t"):
                    return b.decode().rstrip("\r\n").split("\t")[1:]

    async def witness(self, stage: str, name: str) -> None:
        async with asyncio.timeout(85 if stage == "bootstrap" else 12):
            for p in self.procs.values():
                p.stdin.write((name + "\n").encode())
                await p.stdin.drain()
            store = name.split("-")[0]
            allrows = []
            for role in ROLES:
                r = await self.read(role)
                require(len(r) == 8 and r[:5] == ["OWNERS", name, role, str(self.meta[role][0]), store], "owner frame")
                owners = [x.split(",") for x in r[6:]]
                require({(int(x[0]), x[1]) for x in owners} == {self.meta[x][:2] for x in ROLES[:2]}, "ownership")
                require(
                    sum(int(x[3]) for x in owners) == 31
                    and all(int(x[2]) > 0 and int(x[3]) > 0 and x[4:] == ["Integer:1"] * 4 for x in owners),
                    "service markers",
                )
                require(self.baseline.setdefault((role, store), r[5:]) == r[5:], "owner generation drift")
                allrows.append(r[6:])
            require(allrows[0] == allrows[1] == allrows[2], "member disagreement")
            with (self.out / "topology.jsonl").open("a") as f:
                print(json.dumps([stage, name, self.meta, allrows]), file=f)

    async def stop(self) -> None:
        def gone(pid: int) -> bool:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return True
            return False

        evidence = {}
        for role, p in reversed(self.procs.items()):
            forced = False
            try:
                if p.returncode is None:
                    p.stdin.write(b"stop\n")
                out, _ = await asyncio.wait_for(p.communicate(), 60)
            except (TimeoutError, ConnectionError):
                forced = True
                if p.returncode is None:
                    p.kill()
                out, _ = await p.communicate()
            with (self.out / (role + ".log")).open("ab") as f:
                f.write(out)
            evidence[role] = dict(
                pid=p.pid,
                status=p.returncode,
                gone=gone(p.pid),
                forced=forced,
                stop=b"PY601\tSTOP\t" + role.encode() + b"\n" in out,
            )
        save(self.out / "shutdown.json", evidence)
        require(
            all(not r["forced"] and r["status"] == 0 and r["gone"] and r["stop"] for r in evidence.values()), "shutdown"
        )

    def origins(self) -> None:
        require(self.inputs == {str(p): sha(p) for p in self.classes.iterdir()}, "helper drift")
        save(
            self.out / "actual-loads.json",
            {k: scan(self.out / (k + ".classes"), self.profile, k, self.classes) for k in ROLES},
        )
