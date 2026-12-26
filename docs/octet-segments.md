# Extract and assemble binary segments

Use `plaina.octet_segments` to select a complete binary field or concatenate
independently wired binary segments. These operations preserve every octet,
including NUL and non-UTF-8 data. They perform no file I/O or text decoding.

```python
from plaina.octet_segments import extract_octets, concat_octets
from plaina.hex_nodes import encode_hex

assert extract_octets([170, 187, 0, 255, 16, 204], 2, 3) == [0, 255, 16]
assert encode_hex(extract_octets([170, 187, 0, 255, 16, 204], 2, 3)) == "00ff10"
assert extract_octets([170] + [7] * 4096 + [187], 1, 4096) == [7] * 4096
assert extract_octets([], 0, 0) == []
assert concat_octets([[170, 187], [], [0, 255, 16]]) == [170, 187, 0, 255, 16]
assert encode_hex(concat_octets([[170, 187], [], [0, 255, 16]])) == "aabb00ff10"
assert concat_octets([]) == []
```

`extract_octets(input, start, count)` requires a built-in octet list and
nonnegative built-in integer selectors of at most 256 bits. It requires
`start <= len(input)` and `count <= len(input) - start`. An impossible range
raises `invalid_selection` without clamping; an empty range at the end is valid.
Every member is validated even when count is zero.

`concat_octets(parts)` requires a built-in list of up to 256 built-in octet lists.
Order, duplicates and empty parts are preserved. Octets must be built-in integers
in 0..255, excluding bool and subclasses. Each input and the combined result are
capped at 16384 octets. Total count is checked before constructing the flattened
result. No error returns a partial prefix. Callers must not mutate arguments
during validation; results are detached.

Both helpers bound their combined named request and complete output map using
public `Limits(max_bytes=65536, max_depth=16, max_values=32768)`. Retained leaves
also bound the entire request including all Observations and Sources. JSON keys,
punctuation and envelope overhead count. A count-valid request can therefore
exceed the byte budget. Codec/count excess raises `size_limit`, invalid Unicode
raises `invalid_utf8`, and malformed types or envelopes raise `invalid_command`.
The codec checks the complete request before field selection or envelope
validation, so even an unselected member with invalid Unicode raises
`invalid_utf8`. Errors contain no payload. Runtime budgets and generic JSON
array limits remain unchanged.

## Publish, wire, retain and correct

`segments_definition(code, operation)` accepts exactly `extract` and `concat`,
selecting `execute_extract` or `execute_concat`. Each detached declaration is an
ordinary pure leaf with no effects, defaults or mutable state, one null-schema
`run` action and one typed octet `value` output. Extract has typed octet `input`
and generic tagged-JSON `start` and `count` value ports. Concat has a single
many-cardinality typed octet `parts` port. These schemas wire directly to existing
Hex nodes without declaration edits.

At the leaf ABI, Extract consumes one Observation per input. Concat consumes
`{"parts":{"value":{"kind":"json","value":[TAGGED_OCTETS,...]},"sources":[...]}}`.
Runtime supplies those tagged values in binding order; the leaf never sorts or
deduplicates them. Both leaves return `{"value":{"kind":"json","value":[...]}}`.
Runtime owns original sources, captured revisions and retained execution evidence.

The following complete example uses only the installed public API. Run it with
the candidate wheel's target directory on `PYTHONPATH`. It creates a temporary
workspace, retains actual installed Python sources with FileStore, wires both
compositions, corrects an admitted range failure, and reopens the workspace.

```python
from copy import deepcopy
import hashlib
import importlib
from pathlib import Path
from tempfile import TemporaryDirectory
import uuid

from plaina.definitions import text_definition
from plaina.hex_nodes import hex_definition
from plaina.node_library import node_definition
from plaina.octet_segments import segments_definition
from plaina.runtime import open_workspace


def call(runtime, op, args, identity=None):
    receipt = runtime.invoke({"id": identity or uuid.uuid4().hex, "op": op, "args": args})
    assert receipt["error"] is None, receipt
    return receipt


def retain(runtime, root, module):
    path = Path(importlib.import_module("plaina." + module).__file__).resolve()
    file = call(runtime, "file.reference", {"owner": root, "path": str(path)})["refs"]["file"]
    capture = call(runtime, "source.capture", {"file": file})["refs"]["capture"]
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None, "Use an installed wheel"
    return {"source": capture, "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}


def publish(runtime, body):
    ref = call(runtime, "definition.put", {"body": body})["refs"]["definition"]
    return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}


def add(key, definition, settings=None, state=None):
    child = {"key": key, "definition": definition, "settings": settings or {}}
    if state is not None:
        child["initial_state"] = state
    return {"kind": "add", "child": child}


def wire(source, target, port="input", order=0):
    return {"kind": "connect", "binding": {
        "source": {"child": source, "port": "value"},
        "target": {"child": target, "port": port}, "order": order, "read": "current"}}


def preview(runtime, node):
    return runtime.evaluate({"node": node, "port": "value"})


def output(runtime, receipt):
    return runtime.read({"kind": "execution_output", "execution": receipt["refs"]["execution"],
                         "port": "value"})


def run_args(runtime, node):
    return {"target": {"node": node, "port": "run"}, "inputs": {}, "parent": None,
            "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"]}


with TemporaryDirectory() as scratch:
    workspace = Path(scratch) / "workspace"
    with open_workspace(workspace) as runtime:
        root = call(runtime, "composition.create", {"name": "Binary fields"})["refs"]["composition"]
        codes = {name: retain(runtime, root, name)
                 for name in ("text", "node_library", "hex_nodes", "octet_segments")}
        definitions = {
            "text": publish(runtime, text_definition(codes["text"])),
            "json": publish(runtime, node_definition(codes["node_library"], "decode_json")),
            "decode": publish(runtime, hex_definition(codes["hex_nodes"], "decode")),
            "encode": publish(runtime, hex_definition(codes["hex_nodes"], "encode")),
            "extract": publish(runtime, segments_definition(codes["octet_segments"], "extract")),
            "concat": publish(runtime, segments_definition(codes["octet_segments"], "concat"))}
        edits = [
            add("frame", definitions["text"], state={"text": "aabb00ff10cc"}),
            add("frame_decode", definitions["decode"]),
            add("selector", definitions["text"], state={"text": "5"}),
            add("selector_json", definitions["json"]),
            add("extract", definitions["extract"], {"count": {"kind": "json", "value": 3}}),
            add("field_hex", definitions["encode"]),
            add("late", definitions["text"], state={"text": "00ff10"}),
            add("late_decode", definitions["decode"]),
            add("early", definitions["text"], state={"text": "aabb"}),
            add("early_decode", definitions["decode"]),
            add("concat", definitions["concat"]), add("joined_hex", definitions["encode"]),
            wire("frame", "frame_decode"), wire("frame_decode", "extract"),
            wire("selector", "selector_json"), wire("selector_json", "extract", "start"),
            wire("extract", "field_hex"), wire("late", "late_decode"),
            wire("early", "early_decode"), wire("late_decode", "concat", "parts", 20),
            wire("early_decode", "concat", "parts", 5), wire("concat", "joined_hex")]
        refs = call(runtime, "graph.edit", {"composition": root,
            "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": edits})["refs"]
        assert preview(runtime, refs["joined_hex"])["value"] == {"kind": "text", "value": "aabb00ff10"}
        assert preview(runtime, refs["extract"])["error"]["code"] == "invalid_selection"
        args = run_args(runtime, refs["extract"])
        failed = call(runtime, "execution.submit", args, "failed-field")
        failed_body = runtime.inspect(failed["refs"]["execution"])["body"]
        assert failed_body["status"] == "failed" and failed_body["outputs"] is None
        assert output(runtime, failed)["error"]["code"] == "execution_unsuccessful"
        call(runtime, "state.compare_set", {"instance": refs["selector"],
            "expected_revision": runtime.inspect(refs["selector"])["body"]["state_revision"],
            "value": {"text": "2"}})
        assert call(runtime, "execution.submit", args, "failed-field") == failed
        assert preview(runtime, refs["field_hex"])["value"] == {"kind": "text", "value": "00ff10"}
        success = call(runtime, "execution.submit", args, "corrected-field")
        saved = deepcopy(output(runtime, success))
        assert saved["value"] == {"kind": "json", "value": [0, 255, 16]}
        joined = call(runtime, "execution.submit", run_args(runtime, refs["concat"]), "joined-segments")
        assert output(runtime, joined)["value"] == {"kind": "json", "value": [170, 187, 0, 255, 16]}
    with open_workspace(workspace) as runtime:
        assert output(runtime, success) == saved
        assert runtime.inspect(failed["refs"]["execution"])["body"] == failed_body
        assert call(runtime, "execution.submit", args, "failed-field") == failed
```

Publication, wiring, edits and preview submit no work. Only an explicit `run`
creates an occurrence, and it does not activate connected consumers. Inspect
status: accepted means admitted, while the retained status establishes success
or failure. Saved-output reads and exact same-command replay use retained evidence
without reevaluating producers, including after reopen. Correct inputs with
revision-checked public commands and use a fresh command ID for a new attempt.
Wrong tags and missing required inputs fail before admission; impossible ranges
are admissible semantic failures. Original failed evidence remains available.

## Verify the installed candidate

From the checkout in PowerShell, use the development interpreter with the
declared build and test dependencies and a task-owned `TEMP` directory:

```powershell
$python = (Get-Command python).Source
$scratch = Join-Path $env:TEMP ([guid]::NewGuid())
& $python -B tests/test_octet_segments.py $scratch
if ($LASTEXITCODE) { throw 'Candidate installation failed' }
$env:PYTHONPATH = Join-Path $scratch 'target'
& $python -B -m pytest tests/test_octet_segments.py tests/test_hex_nodes.py tests/test_base32_nodes.py tests/test_byte_crc32.py -q -p no:cacheprovider
```

The build helper copies candidate sources and builds with `--no-index --no-deps`,
then installs into its own target. It never installs into the shared dependency
environment. Tests verify installed candidate bytes, real source captures,
SQLite persistence, binding order, retained failures and these executable examples.
See [Hex nodes](hex-nodes.md), [Runtime](runtime.md) and [serialization](serialization.md).
