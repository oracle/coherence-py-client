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
public `phx.ocir.io/odx-stateservice/coherence-ce-ci` repository. Publish the
image for each new patch when its Maven artifacts are released. If the exact
tag is missing, the pull fails and reports which tag needs to be published.
The full integration workflow builds its two-member fixtures locally,
including the TLS cases.
The four release lines with vector search include the Coherence HNSW module.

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

For the public OCIR repository used by CI, set `COHERENCE_CE_IMAGE_REPOSITORY`
to `phx.ocir.io/odx-stateservice/coherence-ce-ci`. Set the
`COHERENCE_CE_OCIR_USERNAME` and `COHERENCE_CE_OCIR_AUTH_TOKEN` repository
secrets for a principal authorized to push to that specific repository.
See [OCI Container Registry repository setup](https://docs.oracle.com/en-us/iaas/Content/Registry/Tasks/registrycreatingarepository.htm).

For the full upstream images, the existing Coherence `coherence-docker`
module builds and pushes them using the `docker` and `docker-push` Maven
profiles. Run the official recipe from the release checkout with
`-Ddocker.registry=ghcr.io/oracle` and authorize the upstream publishing
repository on the existing `coherence-ce` package. Inspect the original
push error before changing organization policy or replacing credentials.
See the [upstream build instructions](https://github.com/oracle/coherence/tree/main/prj/coherence-docker)
and [GitHub package access controls](https://docs.github.com/en/packages/learn-github-packages/configuring-a-packages-access-control-and-visibility).
