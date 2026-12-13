# Supplied bzip2 nodes

Use `plaina.bzip2_nodes` to compress supplied octets or inspect one complete
bzip2 stream. These ordinary pure leaves do not infer an encoding, read Files,
extract archives, publish files, activate producers or launch external tools.
They implement the bzip2 stream boundary, independently of ZIP_BZIP2 and gzip.

```python
import bz2
from plaina.bzip2_nodes import compress_octets, decompress_octets

hello = list(bytes.fromhex(
    "425a68363141592653591931653d00000081000244a000219a68334d07338bb9229c28480c98b29e80"))
assert decompress_octets(hello) == [104, 101, 108, 108, 111]
compressed = compress_octets([104, 101, 108, 108, 111])
decoder = bz2.BZ2Decompressor()
assert decoder.decompress(bytes(compressed), max_length=16385) == b"hello"
assert decoder.eof and not decoder.unused_data
assert compress_octets([104, 101, 108, 108, 111]) == compressed
assert compress_octets([]) and decompress_octets(compress_octets([])) == []
```

Helpers require built-in lists of built-in integers 0 through 255. Booleans,
subclasses and malformed later members are refused before byte conversion.
Callers must not mutate requests during validation. Returned values are detached.
Compression uses standard-library `bz2` at fixed level 6; identical input produces
identical output within the same installed candidate. Empty input produces a
valid nonempty stream. Cross-version byte identity is not promised.

Decompression accepts bzip2 block-size levels 1 through 9. It uses one
`BZ2Decompressor.decompress(..., max_length=16385)` call, checks the 16384-octet
ceiling before constructing an expanded list, and requires `eof` with no
`unused_data`. Empty compressed input, truncated headers/blocks/trailers,
checksum corruption, concatenated streams and every trailing byte (including
NUL) raise sanitized `invalid_command`, without partial output. Excess expansion
raises `size_limit`. Checksums detect corruption; they do not authenticate data.

## Declarations and budgets

`bzip2_definition(code, operation)` accepts exactly `"compress"` and
`"decompress"`, selecting `execute_compress` and `execute_decompress` respectively.
Malformed Code and unsupported operations raise `invalid_declaration`. The
factory detaches its declaration without reading Code. Actual source capture,
SHA-256 and installed artifact checks occur through `definition.put`.

Each leaf declares pure behavior, `effects=[]`, empty defaults and empty object
state. Ports are required `input` value, null `run` action and `value` output,
each cardinality one. Both value schemas exactly match the existing
[base64 octet ports](base64-nodes.md): `{"kind":"json","value":[104,101,108,108,111]}`.
Leaf requests are `{"input":{"value":VALUE,"sources":[SOURCE,...]}}`; outputs
are `{"value":VALUE}`. Runtime preserves inherited evidence sources.

Raw input and output arrays each have an inclusive 16384-octet ceiling. Complete
helper requests, tagged helper results, complete leaf Observation maps including
sources, and complete output maps pass through the public JSON codec with
`Limits(max_bytes=65536,max_depth=16,max_values=32768)`. Wrapper punctuation
counts. Resource limits raise `size_limit`, including Python's decimal digit
limit for integers in source metadata such as capture selection offsets.
Invalid Unicode in metadata raises `invalid_utf8`. Other malformed inputs raise
`invalid_command`. Errors contain no supplied data. Successful data is never
truncated.

For example, `[255]*16383+[10]` occupies exactly 65536 compact JSON bytes;
replacing 10 with 100 exceeds the helper input budget. Tagged expanded output
with 16377 leading 255s followed by 10 fits exactly. A complete output map with
16374 leading 255s followed by `[10,0]` fits exactly. Helper success does not
guarantee that a larger leaf envelope fits. Incompressible input can produce an
oversized compressed result. Runtime admission, cumulative evaluation and
persistence budgets remain unchanged. There are no new dependencies.

## Installed composition and deliberate retention

Run this example against an installed wheel. It captures the actual installed
source through real FileStore commands, publishes editable definitions and wires:

```text
Text -> Encode Text -> Compress Bzip2 -> Encode Base64
     -> Decode Base64 -> Decompress Bzip2 -> Decode Text
```

```python
import hashlib
import importlib
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from plaina.definitions import text_definition
from plaina.runtime import open_workspace
import plaina.base64_nodes as base64
import plaina.bzip2_nodes as bzip2
import plaina.node_library as library

with TemporaryDirectory() as scratch:
    path = Path(scratch) / "workspace"
    with open_workspace(path) as runtime:
        def command(op, args, identity=None):
            receipt = runtime.invoke({"id": identity or uuid4().hex, "op": op, "args": args})
            assert receipt["error"] is None, receipt
            return receipt

        root = command("composition.create", {"name": "Bzip2 transport"})["refs"]["composition"]

        def code(module):
            source = Path(module.__file__).resolve()
            file = command("file.reference", {"owner": root, "path": str(source)})["refs"]["file"]
            capture = command("source.capture", {"file": file})["refs"]["capture"]
            return {"source": capture, "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
                    "artifact_sha256": runtime.describe()["artifact_sha256"], "entrypoint": "unused"}

        text_code = code(importlib.import_module("plaina.text"))
        library_code, bzip2_code, base64_code = code(library), code(bzip2), code(base64)
        bodies = {
            "text": text_definition(text_code),
            "utf8": library.node_definition(library_code, "encode_text"),
            "compress": bzip2.bzip2_definition(bzip2_code, "compress"),
            "encode64": base64.base64_definition(base64_code, "encode"),
            "decode64": base64.base64_definition(base64_code, "decode"),
            "decompress": bzip2.bzip2_definition(bzip2_code, "decompress"),
            "decoded": library.node_definition(library_code, "decode_text"),
        }
        definitions, edits = {}, []
        for key, body in bodies.items():
            ref = command("definition.put", {"body": body})["refs"]["definition"]
            definitions[key] = {"ref": ref, "revision": runtime.inspect(ref)["revision"]}
            child = {"key": key, "definition": definitions[key], "settings": {}}
            if key == "text":
                child["initial_state"] = {"text": "hello"}
            edits.append({"kind": "add", "child": child})
        keys = list(bodies)
        for source, target in zip(keys, keys[1:]):
            edits.append({"kind": "connect", "binding": {
                "source": {"child": source, "port": "value"},
                "target": {"child": target, "port": "input"}, "order": 0, "read": "current"}})
        refs = command("graph.edit", {"composition": root,
            "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": edits})["refs"]
        assert runtime.evaluate({"node": refs["decoded"], "port": "value"})["value"] == {
            "kind": "text", "value": "hello"}

        args = {"target": {"node": refs["decompress"], "port": "run"},
                "expected_definition": definitions["decompress"]["revision"], "inputs": {}, "parent": None}
        receipt = command("execution.submit", args, "retain-decoded-1")
        execution = receipt["refs"]["execution"]
        assert runtime.inspect(execution)["body"]["status"] == "succeeded"
        request = {"kind": "execution_output", "execution": execution, "port": "value"}
        saved = runtime.read(request)
        assert saved["value"] == {"kind": "json", "value": [104,101,108,108,111]}
    with open_workspace(path) as reopened:
        assert reopened.read(request) == saved
        assert reopened.invoke({"id": "retain-decoded-1", "op": "execution.submit", "args": args}) == receipt
```

Construction, publication, wiring, editing, preview and reopen submit no work.
Only explicit `execution.submit` retains an occurrence. Use the same pattern
with the `compress` instance to retain compression separately. Success retains
consumed observations, state and definition revisions, captured code/topology
and outputs. Editing Text with revision-checked `state.compare_set` affects a
fresh preview and fresh command, while old saved evidence remains unchanged.
Reading saved outputs and exact command replay evaluate zero leaves.

An accepted receipt can describe a failed occurrence. Well-typed malformed
streams retain `status="failed"`, `outputs=null` and the original input evidence;
saved output reads return `execution_unsuccessful`. Inspect `status` and `error`,
correct the supplied octets, and submit under a fresh command ID. Changing
arguments under an old ID returns `command_conflict`. Replay never retries the
failed decoder. Failed evidence survives correction and actual close/reopen.

For an effectful producer, first explicitly run it and read its retained octets.
Supply that tagged value as `args["inputs"]["input"]` to the codec. Inspecting,
decoding, reopening and replaying then cannot reactivate the producer. Supplied
value inputs have empty source lists; retain the producer receipt separately
when its provenance matters. Connecting an effectful producer alone does not
authorize current-value evaluation to execute it.

## Candidate checks

From the checkout, choose a fresh owned scratch directory:

```powershell
$python = 'C:/wt/.venvs/f6b544f6baafc7423dd9/Scripts/python.exe'
& $python -B tests/test_bzip2_nodes.py C:/tmp/plaina-bzip2-candidate
$env:PYTHONPATH = 'C:/tmp/plaina-bzip2-candidate/target'
$env:TEMP = 'C:/tmp/plaina-bzip2-candidate/temporary'
$env:TMP = $env:TEMP
& $python -B -m pytest tests/test_bzip2_nodes.py -q -p no:cacheprovider
```

The builder copies the candidate, builds a wheel and installs only into its own
temporary target. It checks module byte equality and records wheel/module
SHA-256 in `provenance.json`. Tests publish actual installed source and verify
artifact identity, real bounded decoding, exact budgets, complete compositions,
effect counts and persisted records across reopen. Installed package checks
use the existing `tests/test_package.py`; configured merged-candidate
qualification and guarded integration remain Workbench responsibilities.
