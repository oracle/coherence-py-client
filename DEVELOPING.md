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
