#!/usr/bin/env bash
# Copyright (c) 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.
set -euo pipefail

wheel=$(realpath "${1:?Expected a client wheel}")
root=$(cd "$(dirname "$0")/../.." && pwd -P)
mkdir "${2:?Supply a new directory outside the checkout}"
cd "$2"
case "$(pwd -P)/" in
    "$root/"*) echo 'Use a directory outside the checkout' >&2; exit 1 ;;
esac

python -I -m venv env
env/bin/python -I -m pip install --disable-pip-version-check --only-binary=:all: "$wheel"
env/bin/python -I -m pip check
env/bin/python -I "$root/tests/wheel_install.py" "$wheel" "$root"

mkdir -p tests/fixtures
touch tests/__init__.py
cp "$root"/tests/{transport_grpc,transport_consumer,extend_peer,extend_proof,extend_connectivity,extend_topics,extend_queues,extend_continuous,extend_navigation}.py tests/
cp -R "$root/tests/fixtures/extend" tests/fixtures/
