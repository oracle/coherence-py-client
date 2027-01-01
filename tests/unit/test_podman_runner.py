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
