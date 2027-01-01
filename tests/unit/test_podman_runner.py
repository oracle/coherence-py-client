# Copyright (c) 2027, Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.

import argparse
import json
from pathlib import Path
from typing import Any

import pytest

from tests import podman as runner


def test_manifest_mismatch_stops_before_container_access(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manifest = tmp_path / "manifest.json"
    runner.save(manifest, {"schema": 1, "fixture_sources": {"modified": "value"}})
    monkeypatch.setattr(runner, "podman", lambda *a, **kw: pytest.fail("must not access Podman"))
    with pytest.raises(ValueError, match="does not match"):
        runner.load_manifest(manifest)


def test_cleanup_removes_partial_start_but_not_other_owners(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cluster = runner.Cluster(tmp_path, {}, "plaintext")
    cluster.containers = ["foreign", "created"]
    cluster.network = cluster.owner
    containers = {"foreign": "someone-else", "created": cluster.owner}
    networks = [cluster.owner]

    def fake(*args: str, **kwargs: Any) -> str:
        if args[0] == "ps":
            name = args[-1].removeprefix("name=^").removesuffix("$")
            return name if name in containers else ""
        if args[0] == "inspect":
            return json.dumps([{"Config": {"Labels": {runner.LABEL: containers[args[1]]}}, "State": {"ExitCode": 0}}])
        if args[0] == "rm":
            del containers[args[1]]
        if args[:2] == ("network", "ls"):
            return json.dumps(networks)
        if args[:2] == ("network", "rm"):
            networks.remove(args[2])
        return ""

    monkeypatch.setattr(runner, "podman", fake)
    with pytest.raises(RuntimeError, match="another run"):
        cluster.close()
    assert containers == {"foreign": "someone-else"}
    assert networks == []
    receipt = json.loads((tmp_path / "cleanup.json").read_text())
    assert receipt["containers"] == [{"name": "created", "exit_code": 0}]
    assert len(receipt["failures"]) == 1


@pytest.mark.parametrize("failure", [RuntimeError("test failed"), KeyboardInterrupt("cancelled")])
def test_test_failure_or_cancel_cleans_up_and_is_not_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: BaseException
) -> None:
    manifest = tmp_path / "manifest.json"
    manifest.write_text("{}")
    monkeypatch.setattr(runner, "preflight", lambda: {})
    monkeypatch.setattr(runner, "load_manifest", lambda _: {})
    closed = []
    monkeypatch.setattr(runner.Cluster, "start", lambda *a: None)
    monkeypatch.setattr(runner.Cluster, "close", lambda self: closed.append(self.owner))

    def fake(args: list[str], **kwargs: Any) -> str:
        if args[0] == "make":
            raise failure
        return ""

    monkeypatch.setattr(runner, "command", fake)
    output = tmp_path / "run"
    args = argparse.Namespace(output=output, manifest=manifest, discovery=False, target="test", timeout=30)
    with pytest.raises(type(failure)):
        runner.run(args)
    assert len(closed) == 1
    assert not json.loads((output / "plaintext/result.json").read_text())["passed"]
    assert not (output / "result.json").exists()


def test_tls_fixture_settings_and_storage_configuration_are_preserved() -> None:
    plain = runner.launch_arguments("member1", "jakarta,-javax", False)
    secure = runner.launch_arguments("member1", "jakarta,-javax", True)
    assert "-Dcoherence.distributed.localstorage=true" in plain
    assert "-Dcoherence.cacheconfig=test-cache-config.xml" in plain
    assert "-Dcoherence.grpc.server.socketprovider=" in plain
    assert "-Dcoherence.grpc.server.socketprovider=tls-files" in secure
    assert "-Dcoherence.security.ca.cert=/certs/guardians-ca.crt" in secure
    assert plain[-1] == secure[-1] == "com.oracle.coherence.python.testing.RestServer"
    assert runner.launch_arguments("member2", "jakarta,-javax,scope", False)[2] == "-Dcoherence.scope=test"


@pytest.mark.asyncio
async def test_discovery_requires_registered_owned_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from coherence import nslookup

    attempts = []
    closed = []

    class Lookup:
        def __init__(self, host: str, port: int):
            self.writer: Any = None

        async def connect(self, address: tuple[str, int]) -> None:
            attempts.append(address)
            if len(attempts) == 1:
                raise ConnectionRefusedError("not started yet")
            self.writer = True

        async def discover_cluster_info(self) -> Any:
            return SimpleNamespace(
                cluster_name="owned", grpc_proxy_endpoints=[] if len(attempts) == 2 else ["127.0.0.1", "1408"]
            )

        async def close(self) -> None:
            closed.append(True)
            if len(closed) == 1:
                raise ConnectionResetError("startup socket reset while closing")

    monkeypatch.setattr(nslookup, "AsyncNSLookup", Lookup)
    assert await runner.discovered_proxy("owned") == "127.0.0.1:1408"
    assert attempts == [("127.0.0.1", 7574)] * 3
    assert len(closed) == 2

    with pytest.raises(RuntimeError, match="another cluster"):
        await runner.discovered_proxy("different-owner")
    assert len(closed) == 3


@pytest.mark.asyncio
async def test_discovery_cannot_pass_using_resolver_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    import coherence
    import tests

    closed = []

    class Session:
        options = SimpleNamespace(address="localhost:1408")

        @staticmethod
        async def create(options: Any) -> Any:
            return Session()

        async def close(self) -> None:
            closed.append(True)

    async def discovered(cluster: str) -> str:
        return "127.0.0.1:1408"

    monkeypatch.setattr(coherence, "Session", Session)
    monkeypatch.setattr(tests, "session_options", lambda _: SimpleNamespace(address="coherence:///127.0.0.1:7574"))
    monkeypatch.setattr(runner, "discovered_proxy", discovered)
    with pytest.raises(RuntimeError, match="fell back"):
        await runner.ready("owned")
    assert closed == [True]


def test_signal_during_cleanup_is_deferred_and_stops_next_phase() -> None:
    import signal

    original = signal.getsignal(signal.SIGTERM)
    finished = []
    with pytest.raises(KeyboardInterrupt, match="during cleanup"):
        with runner.finish_cleanup():
            handler = signal.getsignal(signal.SIGTERM)
            assert callable(handler)
            handler(signal.SIGTERM, None)
            finished.append(True)
    assert finished == [True]
    assert signal.getsignal(signal.SIGTERM) == original
