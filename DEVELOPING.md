<!--
Copyright (c) 2022, Oracle and/or its affiliates.

Licensed under the Universal Permissive License v 1.0 as shown at
http://oss.oracle.com/licenses/upl.
 -->

# Developing Coherence Python Client

### Pre-Requisites
* Use `bash` shell
* [pyenv](https://github.com/pyenv/pyenv) version 2.3.x or later
* [Poetry](https://github.com/python-poetry/poetry) version 2.5.3 or later, installed using Python 3.13 as in CI

### Project Structure
* `bin` - various shell scripts
* `etc` - contains the ProtoBuff .protoc files and other various files
* `coherence` - Python source files and related resources
* `tests` - contains the library test cases in plain Python

### Setup working environment
1. Install Python version 3.11.3

    ```pyenv install 3.11.3```

2. Checkout the source from GitHub and change directory to the project root dir

3. Set pyenv local version for this project to  3.11.3

    ```pyenv local  3.11.3```
4. Set poetry to use python  3.11.3

    ```poetry env use 3.11.3```
5. Install all the required dependencies using poetry

    ```poetry install```
6. For setting up IntelliJ IDE, install the Python and PyEnv plugins
7. Get the full path of the poetry/python virtualenv

    ```poetry env list --full-path```
8. Use the path above to setup the project settings in IntelliJ IDE. See [this](https://www.jetbrains.com/help/idea/creating-virtual-environment.html)

    Use the *Existing Environment* option to use the path above

To regenerate the protobuf sources, install the code-generation dependencies in a supported Poetry environment.

```sh
poetry install --with codegen
poetry run make generate-proto
```

To install the pre-commit hooks and license tooling, use Python 3.11 or later and run `poetry run make validate-setup`.

The default Java integration fixtures use Coherence CE 27.01-SNAPSHOT and require JDK 21.

To build the HTML documentation, use Python 3.13 or later.

```sh
poetry env use python3.13
poetry install --only main,docs
poetry run make docs
```

### Coherence CE release coverage

CI resolves the latest Maven Central patch in the CE lines
`14.1.1-0.x`, `15.1.1-0.x`, `14.1.2-0.x`, `26.1.0-0.x`, and `26.10`,
plus `27.01-SNAPSHOT`. Run `python3 tests/scripts/coherence-releases.py`
to see the exact versions selected today. The resolver fails if the latest
patch is missing a required server module.

CE `14.1.1-0.x` has no published gRPC proxy or JSON serializer module.
The examples workflow checks that this server starts. The Python examples,
NameService, and full integration workflows test the five gRPC-capable lines.
The examples and NameService workflows pull the exact selected tags from the
official public `phx.ocir.io/odx-stateservice/coherence-ce` repository. The
upstream release workflow publishes the images. If the exact tag is missing,
the pull fails and reports which tag needs to be published.
The full integration workflow builds its two-member fixtures locally,
including the TLS cases.
The four release lines with vector search include the Coherence HNSW module.

### POF interoperability

Run the offline checks without Java, Docker or a network connection after installing dependencies.

```sh
poetry run python -m pytest -q tests/unit/test_pof_s1.py tests/unit/test_pof_context.py
```

`tests/fixtures/pof/manifest.json` is a verbatim copy of
[Java S1 1.1.0](https://github.com/oracle/coherence/blob/a2163b9e3d960a980196788d77a8d71c0c643625/prj/test/functional/grpc-client-tck/fixtures/pof/manifest.json).
The tests verify the full SHA-256 before loading 49 wire examples, five invalid
inputs and seven classic portable property cases. The registered class tests
also use the same Account evolution and composite key examples.
See [oracle/coherence#225](https://github.com/oracle/coherence/issues/225) for the Java property vectors.
Set `COHERENCE_POF_MANIFEST` to verify an additional copy against the same pin.
To update, review the upstream schema and vectors, replace the file without
reformatting it, and update the digest, revision, counts and permalink together.

The configured CI matrix checks POF over gRPC v0 and v1 in plaintext and mTLS.
The same cache name is used in two scopes to detect accidental fallback to
the default scope. The stock OCIR images do not require this configuration.

On Python 3.13 each gRPC-capable CE version also runs the pinned
[Java S2 and S3 fixtures](https://github.com/oracle/coherence/tree/a2163b9e3d960a980196788d77a8d71c0c643625/prj/test/functional/grpc-client-tck/fixtures/live)
with separate proxy and storage members. The Python S2 driver uses the Java
runner's isolated JVMs and counters on gRPC v0 and v1. It adds the S1
CompositeKey registration to a temporary copy of S2's instrumented mapping.
Java and Python read and update the same typed entries. The checks cover
missing and previous values, conditional operations, partial bulk reads,
queries and paging.

For each put, overwrite, get, put-all and get-all, S2 resets both members'
application codec counters, captures the client frames and reads the logical
storage bytes without decoding the Account. On POF storage with a POF client,
writes, reads and returned previous values must match Java's reference bytes
and trigger zero Account reads or writes on both members. JSON to POF must
invoke the POF writer on writes and reader on reads. POF to Java must invoke
the corresponding codecs on both sides of the conversion. These measurements
exclude Java application setup, keys, filter processing and event delivery.

A separate key-listener run shares one subscription between a full and a
lite consumer. Java inserts an Account and Python removes the lite listener
with an equivalent key before updating the entry. The test compares the
framed key and both event values and reports registration, update with
delivery, and removal counters separately. It repeats the same overwrite
after unsubscribing and with a standalone lite listener. Compare
`update-with-event`, `update-unsubscribed` and `update-lite` for the same key
type and protocol. Matching bytes alone do not establish pass-through.

POF controls use the same S1 pin. The split-member test also compiles
`tests/fixtures/pof/ControlFixtures.java` against the selected CE version.
It encodes and decodes 44 controls with Java's built-in registrations and
compares their framed bytes with `tests/pof_controls.py`. The first 31 cases
are shared with the JavaScript client. The complete line-oriented UTF-8 output
has SHA-256 `5c47e24004e43becf5e939018888e98d4de5cf07ca5077c0f5da436244115be9`
on the five gRPC releases tested for #329. To generate it separately, run
`java -cp "$CLASSPATH" tests/fixtures/pof/ControlFixtures.java` with the
Coherence CE classpath for the release.

The Python API tests run the eight S1 view transitions on separate writer
and listener sessions for each protocol on POF and Java storage. They install
the 0x14 lite filter before the 0x29 full filter. A same-key update and delete
bound ignored transitions. They also cover a standalone lite listener,
equivalent subscriptions, explicit repair after three gaps, and recreation
after an independent destroy notification.

For the four typed keys, the Account probes log filter registration and
removal separately from the 42 to 43 full update and the 43 to 41 lite exit.
Compare `update-filter-full` and `update-filter-lite` with the key-only
measurements. Even with matching logical bytes, evaluating a predicate can
read application values on storage. No zero-conversion assertion is made
for filtered events.

S3 also exercises filtered events and explicit recovery via the generated
Python gRPC stubs. To reproduce, use a checkout of that commit,
Maven and the JDK selected for the release. For example, with JDK 21 and CE 26.10 run

```sh
poetry run tests/scripts/run-pof-fixtures.sh 26.10 /path/to/coherence/prj/test/functional/grpc-client-tck/fixtures
```

When updating the live fixture pin, review the upstream code and update
`TCK_REVISION` in `.github/workflows/validate.yml` and the link above.
The live harness must carry the same S1 manifest as the offline tests.

### Messaging interoperability

The same script runs a separate [v1 messaging probe](docs/messaging.rst)
once per gRPC release on Python 3.13. To run only this probe from the project
root, reuse the TCK fixtures directory and a Maven classpath file for the
chosen release.

```sh
PYTHONPATH=src:. poetry run python -m tests.messaging /path/to/grpc-client-tck/fixtures /path/to/classpath
```

The probe reuses the S2 launcher with a fresh proxy and storage member.
`tests/fixtures/messaging/MessagingPeer.java` selects the shipped cache
configuration for messaging. The Python test uses the same fixed queue and
topic bindings on every release. No Go installation is required. Look for `verified messaging` lines for JSON
and POF. On 14.1.2, `unavailable` confirms the expected TopicService rejection.

The queue and topic proto files come from the published CE 27.01 build 78
coherence-grpc JAR. Use `poetry run make generate-messaging` to rebuild just
these bindings from the checked-in schemas. The normal `generate-proto`
target also refreshes both schemas from the selected Coherence revision.

### Filtered repair queries

The internal `coherence._repair.RepairQuery` is the backing query for a
values view. It snapshots a deterministic value predicate and derives
the 0x14 lite removal and 0x29 full upsert filters. The view owner will
install the listeners in that order and check the generation before applying
a completed result. The public view API and lifecycle belong to #323 and #324.

`read()` stages every match from the backing `entries(filter=...)` stream.
`read(keys)` returns only matches among those changed keys. Results map
serialized key identities to entries, so a present null, false or zero is
different from a missing row. A successful omission means the key is
outside the view. A filtered response cannot tell whether the key was
deleted, expired or stopped matching. A later point read could race another
write. The caller must keep changes arriving during a query for another pass.

Use `InKeySetFilter` only around the original query, never as an event
filter. The verified restricted keys are strings, booleans, JSON signed
32-bit integers, and POF Integer and Long. Other encodable keys trigger a
fresh server scan with the original predicate, narrowed locally by key
identity. Server errors, malformed rows, overflow, deadlines and cancellation
discard the staged result. They never trigger a retry or imply removals.
Closing a v0 iterator cancels that RPC. On v1 it retires the individual
observer and leaves the shared stream open.

Run `python -m pytest tests/unit/test_repair.py` for controlled interruption
and failure cases. The fixture command above runs the same repair against
an independent writer on both protocols, with JSON and POF clients and
both storage formats. It compares the result with a fresh filtered scan.

### Building and publishing CE test images

The **Build Coherence CE test images** workflow assembles Linux amd64 test
images from the same Maven artifacts, using Distroless Java 17 or 21 bases.
Run it on the default branch with `publish` off to build and smoke-test all
six lines. Each successful build checks the management endpoint and, where
present, the gRPC listener. The workflow builds minimal CE test-server images.

For publication, configure `COHERENCE_CE_IMAGE_REPOSITORY` as a complete
OCI repository path, then dispatch with `publish` enabled. Use a dedicated
test package such as `ghcr.io/oracle/coherence-ce-ci` so the test image
layout does not replace the upstream CE package. The publishing repository
needs write access under the GHCR package's **Manage Actions access**
settings, organization policy must allow package creation, and a package
administrator must make the package public for anonymous pulls. The workflow
uses the repository token with `packages: write`.

To publish the minimal test images to OCIR, set `COHERENCE_CE_IMAGE_REPOSITORY`
to a dedicated package such as `phx.ocir.io/odx-stateservice/coherence-ce-ci`. Set the
`COHERENCE_CE_OCIR_USERNAME` and `COHERENCE_CE_OCIR_AUTH_TOKEN` repository
secrets for a principal authorized to push to that specific repository.
See [OCI Container Registry repository setup](https://docs.oracle.com/en-us/iaas/Content/Registry/Tasks/registrycreatingarepository.htm).

For the full upstream images, the existing Coherence `coherence-docker`
module builds and pushes them using the `docker` and `docker-push` Maven
profiles. The official images are published to
`phx.ocir.io/odx-stateservice/coherence-ce` by the upstream workflow.
See the [upstream build instructions](https://github.com/oracle/coherence/tree/main/prj/coherence-docker).

### Verify an installed wheel

The [transport consumer guide](tests/fixtures/extend/README.md#exercise-an-installed-client)
covers the installed CE 26.10 comparison, including default gRPC JSON, gRPC
POF and native Extend POF on a single storage member. The configured jobs
install an unpublished wheel outside the checkout on each Python version
and exercise both gRPC protocols with JSON and POF over plaintext and
mutual TLS. The NameService jobs check the negotiated gRPC connection.
Keep the candidate wheel digest with each result.

The Python 3.13 split-member jobs also test the same wheel in a fresh virtual
environment outside the checkout. To run only that check, supply the exact
wheel, the pinned TCK fixtures directory and the CE classpath file described
above. The script installs dependencies, checks the installed package against
the archive and starts its own temporary storage and proxy JVMs.

```sh
bash tests/scripts/qualify-wheel.sh "$wheel" "$fixtures" "$classpath_file"
```

Require all eight combinations of v0/v1, JSON/POF and Java/POF storage.
The checks exercise populated disposable caches, empty, singleton and
unrestricted operations, reducer keys and nulls, bulk targets and reuse
after rejection. Empty JSON reducer maps depend on the server and are
tracked separately in [#482](https://github.com/oracle/coherence-py-client/issues/482).

For release sign-off, download the published wheel with
`python -m pip download --no-deps --only-binary=:all: --no-cache-dir "coherence-client==$version"`
into a new directory. Rerun the same command against that file. Match the
logged digest with the PyPI file digest and record the version, SHA-256,
tested CE builds and results in [#481](https://github.com/oracle/coherence-py-client/issues/481).

### Qualify a Java publication for empty JSON reducers

On affected deployments the server can fail while serializing an empty
`ReducerAggregator` result. Python propagates the failure. An exception
cannot establish that a query matched zero rows. Avoid replaying the call
or replacing a failed reduction with an empty dictionary.

The wheel check always exercises empty POF reducers. To run the additional
JSON cases, use an independently verified published CE classpath containing
[the Java fix](https://github.com/oracle/coherence/issues/259) on both the
proxy and storage member. Supply the wheel and fixtures as above.

```sh
bash tests/scripts/qualify-wheel.sh "$wheel" "$fixtures" "$classpath_file" --empty-json-reducers
```

Require `verified reducers` lines for each of `empty-cache`, `no-match`,
`empty-keys` and `populated` in all eight protocol, serializer and storage
combinations. Each line covers a single extractor, a multi-extractor,
a priority wrapper and a composite containing both reducers and Count.
Expect two empty maps and a zero in the empty composite. Require all eight
`verified reducer reuse` lines as well. A failed assertion or RPC fails the
run. Record the wheel digest, server artifact and classpath checksums and
results in [#482](https://github.com/oracle/coherence-py-client/issues/482).
