# Supplied zlib nodes

Use `plaina.zlib_nodes` to encode supplied octets or inspect exactly one RFC1950
zlib-wrapped DEFLATE stream. Both operations return octets. They perform no File,
provider, process or network operations and infer no text encoding.

```python
import zlib
from plaina.zlib_nodes import encode_zlib, decode_zlib

assert decode_zlib([120,156,3,0,0,0,0,1]) == []
assert decode_zlib([120,156,75,76,74,6,0,2,77,1,39]) == [97,98,99]
assert zlib.decompress(bytes(encode_zlib([97,98,99]))) == b"abc"
```

`encode_zlib(octets)` and `decode_zlib(octets)` accept only built-in lists of
built-in integers from 0 through 255. Booleans, subclasses and malformed later
members are refused before conversion. Callers must not mutate inputs during
validation; results are detached. Encoding uses standard-library zlib level 6,
`wbits=15`, without a dictionary. Byte identity across zlib versions is not
promised.

Decoding validates the wrapper and Adler-32 checksum and requires end-of-stream
without leftover input. Empty compressed input, gzip, raw DEFLATE,
dictionary-required streams, truncation, corruption, trailing bytes (including
zero padding) and concatenated streams raise sanitized `invalid_command` errors.
The checksum detects corruption; it does not authenticate data. Inflation uses a
single streaming read capped at 16385 bytes, without an unbounded flush.
Expansion beyond 16384 bytes raises `size_limit` with no successful prefix.

## Declarations and budgets

`zlib_definition(code, operation)` accepts `"encode"` or `"decode"` and selects
the ordinary `execute_encode(context, inputs)` or `execute_decode(context,
inputs)` leaf. Construction detaches the Code record and declaration without
loading source. Unsupported operations and malformed Code, including invalid
Unicode, raise `invalid_declaration` without echoing the supplied data. Runtime
size limits still apply to declarations. Publish installed module bytes through
`file.reference`, `source.capture` and `definition.put`, as below; publication
checks the capture digest and installed artifact identity.

Each declaration has empty object state and defaults, `behavior="pure"`,
`effects=[]`, one required `input` value port, one null-schema `run` action,
and one `value` output, all cardinality one. The value schemas exactly match
`node_library` Encode Text's output: `{"kind":"json","value":[97,98,99]}`.
The leaf ABI consumes `{"input":{"value":VALUE,"sources":[SOURCE,...]}}`
and returns `{"value":VALUE}`. The leaf detaches the complete request before
looking up any fields. Non-string keys and string subclasses raise a sanitized
`invalid_command` even for empty payloads. Runtime owns inherited sources and
execution evidence. Derived octets do not acquire a new source capture.

Input and output arrays each have an inclusive 16384-octet limit. Public
serialization validates and detaches raw helper inputs, tagged helper results,
complete leaf requests (including observation sources) and complete result maps
with `Limits(max_bytes=65536,max_depth=16,max_values=32768)`. Wrapper punctuation
counts. A helper result can fit while its enclosing leaf result exceeds the
budget. Large source observations can exhaust the request budget even for an
empty payload. Incompressible inputs can exceed the encoded output limit.
Budget excess raises `size_limit`; invalid observation data is also rejected on
empty paths. Runtime's own admission, evaluation and retention budgets remain
unchanged. No dependencies are added.

## Compose, retain and correct

Run this example from a scratch directory with an installed wheel and a fresh
`zlib-demo` workspace. It publishes retained installed code and connects ordinary
editable nodes:

```text
Hex Text -> Hex Decode -> zlib Decode -> Decode Text -> Join
```

Only the separate Decode Text node interprets UTF-8. Construction, wiring,
editing and preview submit no occurrences. Submitting Join's `run` retains its
consumed text and all upstream state/definition/code revisions. Submitting zlib
Decode's `run` instead retains the original compressed input and decoded octets.
Neither action activates any downstream consumer.

<!-- zlib-composition-example -->
```python
import hashlib
import importlib
from pathlib import Path

from plaina.definitions import text_definition
from plaina.hex_nodes import hex_definition
from plaina.node_library import node_definition
from plaina.runtime import open_workspace
from plaina.zlib_nodes import zlib_definition


def invoke(runtime, identity, operation, args):
    receipt = runtime.invoke({"id": identity, "op": operation, "args": args})
    assert receipt["error"] is None, receipt
    return receipt


with open_workspace("zlib-demo") as runtime:
    root = invoke(runtime, "page", "composition.create", {"name": "Protocol"})["refs"]["composition"]
    codes = {}
    for name in ["text", "hex_nodes", "zlib_nodes", "node_library"]:
        source = Path(importlib.import_module("plaina." + name).__file__).resolve()
        file = invoke(runtime, "file-" + name, "file.reference", {
            "owner": root, "path": str(source)})["refs"]["file"]
        capture = invoke(runtime, "capture-" + name, "source.capture", {
            "file": file})["refs"]["capture"]
        codes[name] = {"source": capture, "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
            "artifact_sha256": runtime.describe()["artifact_sha256"], "entrypoint": "unused"}
    bodies = {
        "text": text_definition(codes["text"]),
        "hex": hex_definition(codes["hex_nodes"], "decode"),
        "zlib": zlib_definition(codes["zlib_nodes"], "decode"),
        "plain": node_definition(codes["node_library"], "decode_text"),
        "join": text_definition(codes["text"], "join"),
    }
    definitions, edits = {}, []
    for key, body in bodies.items():
        ref = invoke(runtime, "definition-" + key, "definition.put", {"body": body})["refs"]["definition"]
        definitions[key] = {"ref": ref, "revision": runtime.inspect(ref)["revision"]}
        child = {"key": key, "definition": definitions[key], "settings": {}}
        if key == "text":
            child["initial_state"] = {"text": "789c4b4c4a0600024d0127"}
        edits.append({"kind": "add", "child": child})
    for source, target, port in [("text", "hex", "input"), ("hex", "zlib", "input"),
            ("zlib", "plain", "input"), ("plain", "join", "parts")]:
        edits.append({"kind": "connect", "binding": {
            "source": {"child": source, "port": "value"},
            "target": {"child": target, "port": port}, "order": 0, "read": "current"}})
    nodes = invoke(runtime, "graph", "graph.edit", {"composition": root,
        "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": edits})["refs"]
    assert runtime.evaluate({"node": nodes["join"], "port": "value"})["value"] == {
        "kind": "text", "value": "abc"}
    args = {"target": {"node": nodes["join"], "port": "run"},
        "expected_definition": definitions["join"]["revision"], "inputs": {}, "parent": None}
    receipt = invoke(runtime, "retain-abc", "execution.submit", args)
    execution = receipt["refs"]["execution"]
    assert runtime.inspect(execution)["body"]["status"] == "succeeded"
    read = {"kind": "execution_output", "execution": execution, "port": "value"}
    saved = runtime.read(read)
    assert saved["value"] == {"kind": "text", "value": "abc"}
    invoke(runtime, "damage-checksum", "state.compare_set", {"instance": nodes["text"],
        "expected_revision": runtime.inspect(nodes["text"])["body"]["state_revision"],
        "value": {"text": "789c4b4c4a0600024d0126"}})
    decode_args = {**args, "target": {"node": nodes["zlib"], "port": "run"},
        "expected_definition": definitions["zlib"]["revision"]}
    failed = invoke(runtime, "bad-checksum", "execution.submit", decode_args)
    failure = runtime.inspect(failed["refs"]["execution"])["body"]
    assert failure["status"] == "failed" and failure["outputs"] is None
    assert failure["error"]["code"] == "invalid_command"
    invoke(runtime, "correct-checksum", "state.compare_set", {"instance": nodes["text"],
        "expected_revision": runtime.inspect(nodes["text"])["body"]["state_revision"],
        "value": {"text": "789c4b4c4a0600024d0127"}})
    corrected = invoke(runtime, "corrected", "execution.submit", decode_args)
    corrected_read = {**read, "execution": corrected["refs"]["execution"]}
    assert runtime.read(corrected_read)["value"] == {"kind": "json", "value": [97,98,99]}

with open_workspace("zlib-demo") as runtime:
    assert runtime.read(read) == saved
    assert runtime.read(corrected_read)["value"] == {"kind": "json", "value": [97,98,99]}
    assert invoke(runtime, "retain-abc", "execution.submit", args) == receipt
    assert invoke(runtime, "bad-checksum", "execution.submit", decode_args) == failed
    assert runtime.inspect(failed["refs"]["execution"])["body"] == failure
```
<!-- /zlib-composition-example -->

An accepted receipt means admission; inspect the execution status before using
its result. Missing input and wrong tags refuse before admission. A well-typed
checksum failure retains a failed occurrence with null outputs; reading its
output returns `execution_unsuccessful`. Correct the Hex Text using
revision-checked `state.compare_set`, then submit a fresh command ID. Exact
replay returns the original receipt without retrying. Changed arguments under
an old ID return `command_conflict`. Historical outputs and failed evidence
survive correction and close/reopen without reevaluation.

## Candidate checks

From the checkout, use the supplied interpreter and a fresh scratch path:

```powershell
$python = (Resolve-Path .venv/Scripts/python.exe).Path
$scratch = Join-Path $env:TEMP ("plaina-zlib-" + [guid]::NewGuid())
& $python -B tests/test_zlib_nodes.py $scratch
if ($LASTEXITCODE) { throw 'Candidate installation failed' }
$env:PYTHONPATH = "$scratch/target"
$env:TEMP = "$scratch/temporary"
$env:TMP = $env:TEMP
& $python -B -m pytest tests/test_zlib_nodes.py -q -p no:cacheprovider -W error
```

The script copies candidate source, builds an independent wheel without adding
dependencies, installs only into its owned temporary target and records wheel
and module SHA-256 in `provenance.json`. Tests compare the retained FileStore
bytes with the checkout, installed modules and wheel contents, and check the
Runtime artifact identity against the wheel digest. Fixed vectors,
independent standard-library readback, exact boundaries and capped real decoder
allocation check the codec. Real SQLite snapshots and close/reopen check retained
results and absence of implicit occurrences or downstream effects. The executable
example above is also tested. Configured integration qualification remains a
separate check of the exact merged candidate.
