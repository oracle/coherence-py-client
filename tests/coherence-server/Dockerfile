# Copyright (c) 2026, Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl.
ARG BASE_IMAGE
FROM ${BASE_IMAGE}
COPY lib/ /app/lib/
ENV JAVA_TOOL_OPTIONS="-Xmx768m -Dcoherence.wka=127.0.0.1 -Dcoherence.management=all -Dcoherence.management.http=all -Dcoherence.management.http.port=30000 -Dcoherence.grpc.server.port=1408"
EXPOSE 7574 1408 30000
ENTRYPOINT ["/usr/bin/java", "-cp", "/app/lib/*", "com.tangosol.net.DefaultCacheServer"]
