#!/usr/bin/env bash
# Copyright (c) 2026, Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.
set -euo pipefail

image=${1:?Coherence CE image required}
grpc=${2:?gRPC capability required}

# Keep the address advertised by NameService directly reachable from the Linux runner.
docker run --pull always --detach --network host --name coherence-ce \
    -e COHERENCE_CLUSTER=coherence-python-ci \
    -e COHERENCE_LOCALHOST=127.0.0.1 \
    -e COHERENCE_WKA=127.0.0.1 \
    -e COHERENCE_MANAGEMENT=all \
    -e COHERENCE_GRPC_SERVER_ADDRESS=127.0.0.1 "$image"

for ((attempt = 0; attempt < 90; attempt++)); do
    if [[ "$(docker inspect -f '{{.State.Running}}' coherence-ce)" != true ]]; then
        break
    fi
    # Hardened releases challenge unauthenticated requests once management is running.
    if status=$(curl --silent --max-time 2 --output /dev/null --write-out '%{http_code}' \
        http://127.0.0.1:30000/management/coherence/cluster) &&
        [[ "$status" == 200 || "$status" == 401 ]]; then
        if [[ "$grpc" == false ]] || (: </dev/tcp/127.0.0.1/1408) 2>/dev/null; then
            printf 'Coherence CE image %s is ready (gRPC: %s)\n' "$image" "$grpc"
            exit 0
        fi
    fi
    sleep 1
done

docker logs --tail 100 coherence-ce >&2
exit 1
