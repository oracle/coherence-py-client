# Classic POF property vectors

`vectors.json` supplements the [S1 1.0.0 manifest](https://github.com/oracle/coherence/blob/89656f317bf7121324f815edb1d4494afb2fc365/prj/test/functional/grpc-client-tck/fixtures/pof/manifest.json)
(SHA-256 `e34da3f1a87982cd6c6d6d7353791baed09fe8e7cf2709a1e7b6e715157bdc07`).

Each case uses a fresh synthetic `PortableObject` (type 10003, version 0). Replay
each `[method, index, value]` in order. Parse integer strings at the indicated
width, preserving all 64 bits. Compare the resulting bytes with `framedHex`,
which includes one external marker (`15`). Java writes the first property
explicitly even if its index is nonzero. Later typed writes omit zero, false
and null, retain empty strings and compact small integers and true.

For evolution, use S1 type 10002 (`Account`). Version 1 has owner (index 0,
String, default null) and balance (1, Long, default 0). Version 2 adds currency
(2, String, default null). Read `account-v1` as v2 to test the default. Read
`account-v2` as v1, change balance from 42 to 43, and compare the output to
`account-v2-after-v1-edit`. A v2 reader must see Ada, 43, EUR and data version 2.

## Regenerate

Run from this directory with JDK 21 and the [S1 generator's pinned CE jars](https://github.com/oracle/coherence/blob/89656f317bf7121324f815edb1d4494afb2fc365/prj/test/functional/grpc-client-tck/fixtures/pof/generate.py)
in the local Maven repository. `GeneratePortable.java` uses `SimplePofContext`
and `ExternalizableHelper.toBinary` without starting a cluster.

```sh
set -eu
ce="${MAVEN_REPO:-$HOME/.m2/repository}/com/oracle/coherence/ce"
generate() {
    java -Dcoherence.log.level=1 \
        -cp "$ce/coherence/$1/coherence-$2.jar:$ce/coherence-json/$1/coherence-json-$3.jar" \
        GeneratePortable.java "$4"
}
out=$(mktemp -d)
generate 26.10 26.10 26.10 "$out/release.json"
generate 27.01-SNAPSHOT 27.01-20261224.140646-50 27.01-20261224.140933-50 "$out/snapshot.json"
cmp "$out/release.json" "$out/snapshot.json"
cmp "$out/release.json" vectors.json
```
