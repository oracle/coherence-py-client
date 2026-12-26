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

# run.py launches a fresh executable per request. Use the current Poetry environment.
export PYTHONPATH="$PWD/src"
cat >"$work/driver" <<'DRIVER'
#!/usr/bin/env bash
exec python tests/scripts/pof-live.py "$@"
DRIVER
chmod +x "$work/driver"
python "$fixtures/live/run.py" --classpath-file "$work/classpath" --skip-reference --driver "python:v1:$work/driver"
python "$fixtures/live/recovery.py" --classpath-file "$work/classpath"
