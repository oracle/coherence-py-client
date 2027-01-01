# Integration tests on Oracle Linux 9 with rootless Podman

The Podman path packages the existing Java test application with Maven, builds a
local OCI image with `podman build`, and launches the existing test suites. It
does not require Docker, a Docker socket, Compose, or execution of a Jib goal.
The existing Docker CI path is unchanged.

Use a dedicated OL9 host or VM. A container running an OL9 userspace on another
host kernel does not qualify the OL9 rootless networking, cgroups or SELinux path.

## Prepare the host

Install the [Oracle Linux Podman packages](https://docs.oracle.com/en/operating-systems/oracle-linux/podman/install.html)
(including `container-selinux`), Maven, Make, OpenSSL, Git, a JDK compatible with the
chosen Coherence version, and Python 3.11 or newer. For example, as an administrator:

```sh
sudo dnf install podman container-selinux java-21-openjdk-devel maven make openssl git python3.11 python3.11-pip
```

Run all subsequent commands as an ordinary user. Check that the user has subordinate
UID/GID ranges in `/etc/subuid` and `/etc/subgid`, and that `podman info` reports
rootless operation. Keep SELinux enforcing. Put the checkout and Podman storage on
a local Linux filesystem, not an NFS or host-shared mount. Reserve at least four
CPUs, 8 GiB memory and sufficient disk for Maven dependencies, Python environments
and container layers (32 GiB for a dedicated VM is a reasonable starting point).
Each fixture retains its existing 2 GiB Java heap; each container is limited to
3 GiB and 2,048 processes.

Install the repository's Python dependencies with the Poetry version used by CI:

```sh
python3.11 -m venv ../poetry
../poetry/bin/pip install poetry==2.5.3
../poetry/bin/poetry env use python3.11
../poetry/bin/poetry install
export JAVA_HOME=/usr/lib/jvm/java-21
export PATH="$JAVA_HOME/bin:$PATH"
```

## Build, then run

Choose an explicit Coherence version and the corresponding base image and Jakarta
or Javax profile from `tests/scripts/coherence-releases.py`. These inputs are not
silently upgraded by the Podman runner. The following illustrates CE 26.10:

```sh
../poetry/bin/poetry run make podman-build \
  COHERENCE_VERSION=26.10 \
  COHERENCE_BASE_IMAGE=gcr.io/distroless/java21-debian13 \
  PODMAN_PROFILES=jakarta,-javax \
  PODMAN_BUILD_DIR="$PWD/build/ol9-image"

../poetry/bin/poetry run make podman-test \
  PODMAN_BUILD_DIR="$PWD/build/ol9-image" \
  PODMAN_RUN_DIR="$PWD/build/ol9-run"
```

Use `PODMAN_TEST_TARGET=test` for releases without the AI tests, as in the existing
Docker runner. Both output directories must be new; failures and prior receipts
are never overwritten. Run directories must have no spaces because the existing
certificate-generation script does not support them. No image is pushed to a registry.

The build records the resolved base image, local image ID, fixture source hashes,
runtime JAR hashes and launch arguments in `manifest.json`. Prefer a base image
reference with `@sha256:...` when reproducing a recorded build. Maven packaging and
runtime dependency copying are independent of image construction. The runner reads
the member and secure-profile settings already declared in `tests/java/pom.xml`
as data; it does not invoke the Jib plugin. Cache configuration, storage-enabled
members, main class and JVM flags remain the same as the Docker fixtures. A run
rejects changed fixture sources, JARs or a missing image before launching a cluster.

## Networking and TLS

Plaintext and mutual TLS run sequentially on a rootless bridge with DNS aliases
`server1` and `server2`. Published ports bind only to guest/host loopback: 1408,
8080, 30000, 9612 and 9613. These ports must be free. The runner does not stop other
containers or services to free them.

The runner generates fresh fixture certificates in the run directory and mounts
that task-owned directory read-only with shared SELinux relabelling (`:ro,z`). It
does not relabel the checkout or disable SELinux. The existing TLS tests verify the
fixture CA and the `Star-Lord` identity using their explicit name override; client
certificates are required. This is the test fixture identity, not a production TLS
configuration recommendation.

`podman-test` also runs the existing NameService suite in a separate single-member
host-network phase, using `coherence:///127.0.0.1:7574`. Like the existing stock
NameService suite, it starts `DefaultCacheServer` rather than the fixture HTTP
server; management HTTP and metrics are disabled in this phase. It binds Coherence to loopback
so the advertised gRPC address is reachable by the test client. This phase requires
7574 and 1408 to be free. Rootless bridge addresses are not substituted
for a working advertised endpoint. Run the lower-level command without `--discovery`
when only bridge integration is intended; that does not qualify NameService:

```sh
../poetry/bin/poetry run python -m tests.podman run \
  --manifest build/ol9-image/manifest.json --output build/bridge-only
```

Startup waits for actual cache-service negotiation and an operation, not merely a
REST endpoint or a fixed sleep. Discovery additionally polls the read-only NameService
registration for this run's unique cluster name, checks the exact advertised proxy,
and rejects resolver fallback. An unrelated service already occupying the discovery
ports cannot satisfy that check. The existing session tests include readiness,
outage, retained-handle reconnect and listener recovery for v0/v1 where supported.
TLS reconnect remains end to end through the opaque relay used by those tests.
This does not establish changed-NameService-endpoint failover or replay of an
uncertain mutation.

## Evidence and cleanup

Keep the build and run directories. They contain environment information, Maven
and image-build logs, JAR/image identities, readiness and pytest output, server
logs, container inspection/exit records, and cleanup/results JSON. Containers use
the explicit `k8s-file` log driver so fixture output belongs to the container rather
than depending on the host journal's shared retention policy. A successful
command alone is not a replacement for reviewing these receipts.

Names and ownership labels are unique per phase. On success, test failure, timeout,
SIGINT or SIGTERM, the runner stops and removes only its own containers and network,
and checks their absence. Stop signals received during cleanup are deferred until
cleanup finishes, then prevent the next phase from starting. Test subprocess groups have a finite timeout; there is
no automatic retry. SIGKILL or host failure cannot execute cleanup: use the labels
and exact names in retained receipts to inspect/remove abandoned task resources.
Do not use global `podman system prune` for cleanup. Built images and evidence stay
available for inspection and can be removed explicitly after review.

Local VM tooling is optional; Lima, for example, supplies an
[Oracle Linux 9 template](https://lima-vm.io/docs/templates/). Record the VM image
digest, kernel/architecture, Podman version and resource allocation alongside the
receipts. macOS Podman-machine or a generic Fedora VM is not OL9 qualification.
