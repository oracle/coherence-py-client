#!/usr/bin/env bash
# Copyright (c) 2026, Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.
set -euo pipefail

version=${1:?Coherence CE version required}
fixtures=${2:?Path to grpc-client-tck/fixtures required}
cmp tests/fixtures/pof/manifest.json "$fixtures/pof/manifest.json"

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

# Resolve just the CE server modules, including the configured snapshot repository.
mvn -B -ntp -f tests/java/coherence-python-test -P-javax,-jakarta \
    -Dcoherence.version="$version" dependency:build-classpath -Dmdep.outputFile="$work/classpath"

# The typed client driver reuses the pinned S2 measurement and isolated JVMs.
export PYTHONPATH="$PWD/src:$PWD"
python tests/scripts/pof-interop.py "$fixtures" "$work/classpath"
python "$fixtures/live/recovery.py" --classpath-file "$work/classpath"

# Separate v1 services with a native Java queue and topic peer.
python -m tests.messaging "$fixtures" "$work/classpath"

# Qualify the exact supplied wheel with the same CE dependencies in a fresh cluster.
if [[ $# -ge 3 ]]; then
    bash tests/scripts/qualify-wheel.sh "$3" "$fixtures" "$work/classpath"
fi
