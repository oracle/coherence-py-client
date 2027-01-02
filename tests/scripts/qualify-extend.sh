#!/usr/bin/env bash
# Copyright (c) 2027 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.
set -euo pipefail

export EXTEND_COHERENCE_JAR=$(realpath "${EXTEND_COHERENCE_JAR:?Expected the CE 26.10 core JAR}")
export EXTEND_GRPC_CLASSPATH=$(realpath "${EXTEND_GRPC_CLASSPATH:?Expected the CE 26.10 classpath file}")
unset COHERENCE_SERVER_ADDRESS
cd "${1:?Supply the directory created by install-consumer.sh}"
# First use only the runtime dependencies. The test harness then exercises
# loss, cancellation, TLS and both messaging profiles in a separate process.
env/bin/python -E -s -m tests.transport_consumer
env/bin/python -I -m pip install --disable-pip-version-check --only-binary=:all: 'pytest~=9.2.0' 'pytest-asyncio~=1.5.0'
env/bin/python -I -m pip check
env/bin/python -E -s -m pytest -q -s tests/extend_proof.py tests/extend_connectivity.py tests/extend_continuous.py tests/extend_navigation.py
