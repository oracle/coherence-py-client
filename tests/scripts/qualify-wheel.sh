#!/usr/bin/env bash
# Copyright (c) 2026, 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.
set -euo pipefail

wheel=$(realpath "${1:?Path to the candidate wheel required}")
fixtures=$(realpath "${2:?Path to grpc-client-tck/fixtures required}")
classpath=$(realpath "${3:?Path to the CE classpath file required}")
shift 3
tests=$(cd "$(dirname "$0")/.." && pwd)
cmp "$tests/fixtures/pof/manifest.json" "$fixtures/pof/manifest.json"

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
cd "$work"
python -I -m venv env
env/bin/python -I -m pip install --disable-pip-version-check --only-binary=:all: "$wheel"
env/bin/python -I -m pip check

# Copy only the standalone checks. Ignore PYTHONPATH, the user site and any
# active Poetry environment, including an editable install of the checkout.
mkdir tests
touch tests/__init__.py
cp "$tests"/{installed_wheel,wheel_install,empty_reducers,empty_selection,aggregate_results,bulk_targets}.py tests/
env/bin/python -E -s -m tests.installed_wheel "$wheel" "$fixtures" "$classpath" "$@"
