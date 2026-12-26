#!/usr/bin/env bash
# Copyright (c) 2026, Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.
set -euo pipefail

version=${1:?Coherence CE version required}
grpc=${2:?gRPC capability required}
server_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../coherence-server" && pwd)
target_dir="$server_dir/target"
maven_args=(-B -ntp)
if [[ "$grpc" == true ]]; then
    maven_args+=(-Pgrpc)
elif [[ "$grpc" != false ]]; then
    echo "gRPC capability must be true or false" >&2
    exit 1
fi
if [[ "$version" == *-SNAPSHOT ]]; then
    maven_args+=(-U)
fi
if [[ "${COHERENCE_WITH_HNSW:-false}" == true ]]; then
    maven_args+=(-Phnsw)
fi

mkdir -p "$target_dir"
mvn -f "$server_dir/pom.xml" "${maven_args[@]}" \
    "-Dcoherence.version=$version" "-DoutputDirectory=$target_dir/$version/lib" \
    org.apache.maven.plugins:maven-dependency-plugin:3.11.0:copy-dependencies

if [[ "${3:-}" == --prepare-only ]]; then
    exit 0
fi

cluster_port=${COHERENCE_CLUSTER_PORT:-7574}
grpc_port=${COHERENCE_GRPC_PORT:-1408}
management_port=${COHERENCE_MANAGEMENT_PORT:-30000}
log_file="$target_dir/coherence-$version.log"

nohup java -Xmx768m -Dcoherence.localhost=127.0.0.1 -Dcoherence.wka=127.0.0.1 \
    "-Dcoherence.clusterport=$cluster_port" "-Dcoherence.grpc.server.port=$grpc_port" \
    -Dcoherence.management=all -Dcoherence.management.http=all \
    "-Dcoherence.management.http.port=$management_port" \
    -cp "$target_dir/$version/lib/*" com.tangosol.net.DefaultCacheServer \
    > "$log_file" 2>&1 < /dev/null &
server_pid=$!
echo "$server_pid" > "$target_dir/coherence.pid"

for ((attempt = 0; attempt < 90; attempt++)); do
    if ! kill -0 "$server_pid" 2>/dev/null; then
        break
    fi
    # Hardened releases challenge unauthenticated requests once management is running.
    if status=$(curl --silent --max-time 2 --output /dev/null --write-out '%{http_code}' \
        "http://127.0.0.1:$management_port/management/coherence/cluster") &&
        [[ "$status" == 200 || "$status" == 401 ]]; then
        if [[ "$grpc" == false ]] || (: <"/dev/tcp/127.0.0.1/$grpc_port") 2>/dev/null; then
            printf 'Coherence CE %s is ready (gRPC: %s)\n' "$version" "$grpc"
            exit 0
        fi
    fi
    sleep 1
done

tail -n 100 "$log_file" >&2
kill "$server_pid" 2>/dev/null || true
exit 1
