#!/usr/bin/env bash
# Copyright (c) 2027, Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.
set -euo pipefail

# Use the released client in clean environments, isolated from Poetry and src/.
cd "$(dirname "$0")/../../integrations/langchain"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
python -I -m venv "$work/build"
"$work/build/bin/python" -I -m pip install --only-binary=:all: build
"$work/build/bin/python" -I -m build --outdir "$work/dist"
wheels=("$work/dist/"*.whl)

export LANGCHAIN_COHERENCE_ADDRESS=${LANGCHAIN_COHERENCE_ADDRESS:-127.0.0.1:1408}
for mode in minimum latest; do
    python -I -m venv --clear "$work/test"
    py="$work/test/bin/python"
    requirements=('langchain-core<2')
    if [[ "$mode" == minimum ]]; then
        requirements=(-c requirements.txt langchain-core==1.4.7)
    fi
    "$py" -I -m pip install --only-binary=:all: "${wheels[0]}[test]" "${requirements[@]}"
    "$py" -I -m pip check
    "$py" -I -c 'from importlib.metadata import version; print("LangChain Core", version("langchain-core"), "Coherence", version("coherence-client"))'
    "$py" -I -m pytest -q -rs
done
