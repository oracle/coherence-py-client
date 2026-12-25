# Copyright (c) 2026, Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.
"""Resolve the latest CE patches for the release lines tested by CI."""

import json
import re
from urllib.request import urlopen
from xml.etree import ElementTree

MAVEN = "https://repo.maven.apache.org/maven2/com/oracle/coherence/ce"
IMAGE_REPOSITORY = "phx.ocir.io/odx-stateservice/coherence-ce-ci"
LINES = (
    ("14.1.1-0", r"14\.1\.1-0-(\d+)", "17", "javax", False, False),
    ("15.1.1-0", r"15\.1\.1-0-(\d+)", "17", "jakarta", True, True),
    ("14.1.2-0", r"14\.1\.2-0-(\d+)", "17", "javax", True, False),
    ("26.1.0-0", r"26\.1\.0-0-(\d+)", "21", "jakarta", True, True),
    ("26.10", r"26\.10(?:\.(\d+))?", "21", "jakarta", True, True),
)


def published_versions(artifact):
    with urlopen(f"{MAVEN}/{artifact}/maven-metadata.xml", timeout=20) as response:
        metadata = ElementTree.parse(response)
    return {element.text for element in metadata.findall("./versioning/versions/version")}


def release(line, version, java, profile, grpc, hnsw):
    fixture_profiles = ",jakarta,-javax" if profile == "jakarta" else ",-jakarta,javax"
    if hnsw:
        fixture_profiles += ",hnsw"
    return {
        "line": line,
        "version": version,
        "image": f"{IMAGE_REPOSITORY}:{version}",
        "java": java,
        "profile": fixture_profiles,
        "grpc": grpc,
        "hnsw": hnsw,
        "base": f"gcr.io/distroless/java{java}-debian{'13' if java == '21' else '12'}",
    }


def main():
    core = published_versions("coherence")
    management = published_versions("coherence-management")
    grpc_proxy = published_versions("coherence-grpc-proxy")
    json_serializer = published_versions("coherence-json")
    hnsw_index = published_versions("coherence-hnsw")
    releases = []
    for line, pattern, java, profile, grpc, hnsw in LINES:
        matches = [match for version in core if (match := re.fullmatch(pattern, version))]
        if not matches:
            raise SystemExit(f"No published Coherence CE release found for {line}")
        version = max(matches, key=lambda match: int(match[1] or 0))[0]
        required = {"coherence-management": management}
        if grpc:
            required.update({"coherence-grpc-proxy": grpc_proxy, "coherence-json": json_serializer})
        if hnsw:
            required["coherence-hnsw"] = hnsw_index
        missing = [artifact for artifact, versions in required.items() if version not in versions]
        if missing:
            raise SystemExit(f"{version} matrix artifacts are missing: {', '.join(missing)}")
        releases.append(release(line, version, java, profile, grpc, hnsw))

    releases.append(release("27.01", "27.01-SNAPSHOT", "21", "jakarta", True, True))
    print(
        json.dumps(
            {
                "all": releases,
                "grpc": [entry for entry in releases if entry["grpc"]],
                "core": [entry for entry in releases if not entry["grpc"]],
            }
        )
    )


if __name__ == "__main__":
    main()
