# Index complete records by unique literal strings

`plaina.json_index.index_records(records, path)` returns a lookup object containing
every complete supplied record. Each selected string must be unique, including
when two records are identical. A duplicate rejects the entire request; nothing
is overwritten, grouped or partially returned. Enumeration order is not an API
guarantee. This is a pure transformation, not current queue or dispatch authority.

```python
from plaina.json_index import index_records

assert index_records([
    {"id": "b", "meta": {"n": 2}},
    {"id": "a", "meta": {"n": 1}},
], ["id"]) == {
    "b": {"id": "b", "meta": {"n": 2}},
    "a": {"id": "a", "meta": {"n": 1}},
}
```

## Find conflicts before sending a manifest

Use `plaina.json_index.index_conflicts(records, path)` to locate every row to
review without copying its payload into the report. Positions are zero-based
in the supplied array. Only repeated strings appear, in order of **first**
appearance, with all positions including identical rows.

```python
from plaina.json_index import index_conflicts

rows = [{"id": key} for key in "ABABAC"]
assert index_conflicts(rows, ["id"]) == [
    {"key": "A", "positions": [0, 2, 4]},
    {"key": "B", "positions": [1, 3]},
]
```

Publish `conflict_definition(code)` from the same retained `json_index` module
as Index. This separate pure leaf takes the same `input` and `path`. Its
`conflicts` output is tagged generic JSON; `unique` is a tagged JSON boolean,
true only for a valid array with no repeated keys (including an empty array).
Missing or non-string keys and malformed rows refuse the whole check, even
after an earlier collision. Index itself still rejects duplicates.

1. Connect retained Text to Decode JSON. Wire its current `value` to both the
   check's `input` and the operation's rows input. Set `path` to tagged `["id"]`.
2. Gate the composition's action edge to the operation with
   `{"source":{"child":"check","port":"unique"},"equals":true}`. Evaluate
   either check port to preview. Submit the check's own `run` to retain both
   outputs and their Sources without sending. Running the composition with
   duplicates skips the operation; a failed check fails the frame.
3. Retain the corrected manifest and change the upstream capture selection
   with `state.compare_set` against the observed revision. Preview `[]` and
   `true`, then explicitly submit a new composition frame. The gate reads
   current data, not a saved decision. After reopen, read `execution_output`
   for the original check to review its positions and original capture and
   definition revisions without resubmitting anything.

Uniqueness does not check other provider requirements or guarantee the larger
Index output will fit. The gate controls this route, not independent actions.

## Literal selection and limits

Records must be a built-in list of at most 1024 built-in objects. The path must
be a built-in list of at most 32 built-in strings or nonnegative built-in
integers. Strings address exact object keys; integers address array indices.
For example, `["details", 0, "name"]` traverses an object, array and object.
There is no expression syntax, coercion, normalization or reference resolution.
Empty strings, `__proto__`, slash/dot names and composed/decomposed Unicode
strings remain literal and distinct. Reference-shaped fields are opaque data.

Every selected key must be a built-in strict Unicode string. Missing keys or
indices, wrong intermediate containers, null, numeric, boolean or container keys
reject as `invalid_selection`. An empty path selects the whole record and thus
fails for any nonempty list. `[]` returns `{}` after validating the supplied path.

The complete combined `{"records": records, "path": path}` is validated and
detached before traversal, including all unselected fields and later records.
The complete tagged lookup or conflict list must fit the same
public `Limits(max_bytes=65536, max_depth=16, max_values=16384)`. These inclusive
limits count UTF-8 wire bytes, container depth and value occurrences, including
object keys. Repeating a selected string as an output key can exceed the output
budget even when the input fits. Inputs, returned records and records within
the returned lookup share no mutable data.

Refusals use payload-free `ApiError` with message
`Literal JSON indexing rejected the request`. Codes are `invalid_command` for
malformed operands, subclasses, unsupported/nonfinite values or cycles;
`invalid_utf8` for invalid Unicode; `size_limit` for serialization/count limits;
and `invalid_selection` for traversal, selected-type or duplicate-key failures.
The leaf validates complete Observations, including their sources. Runtime
admission and retained-execution budgets remain unchanged.

## Run a public composition

Install a candidate wheel and run the following Python in a scratch directory.
It publishes the actual installed source bytes through FileStore captures,
places editable Text → Decode JSON → Index → Select → Encode JSON, previews
exact Text `1`, and deliberately captures one Index occurrence. The installed
Runtime must report a non-null artifact identity. See [Runtime](runtime.md),
[Files](files.md) and [node library](node-library.md) for the public contracts.

```python
from hashlib import sha256
from pathlib import Path
from uuid import uuid4
from plaina import json_index, node_library, text
from plaina.definitions import text_definition
from plaina.runtime import open_workspace

def tagged(value):
    return {"kind": "json", "value": value}

with open_workspace("index-workspace") as runtime:
    def command(op, args, identity=None):
        receipt = runtime.invoke({"id": identity or uuid4().hex, "op": op, "args": args})
        assert receipt["disposition"] == "accepted", receipt
        return receipt

    root = command("composition.create", {"name": "Record lookup"})["refs"]["composition"]
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None

    def code(module):
        data = Path(module.__file__).read_bytes()
        file = command("file.create", {"owner": root,
            "relative_path": Path(module.__file__).name, "content": data.decode("utf-8"),
            "encoding": "utf-8", "immutable": True})["refs"]["file"]
        capture = command("source.capture", {"file": file})["refs"]["capture"]
        return {"source": capture, "sha256": sha256(data).hexdigest(),
                "artifact_sha256": artifact, "entrypoint": "unused"}

    library = code(node_library)
    bodies = {
        "text": text_definition(code(text)),
        "index": json_index.index_definition(code(json_index)),
        **{name: node_library.node_definition(library, operation)
           for name, operation in (("decode", "decode_json"), ("select", "select"),
                                    ("encode", "encode_json"))},
    }
    edits = []
    for name, body in bodies.items():
        ref = command("definition.put", {"body": body})["refs"]["definition"]
        child = {"key": name, "definition": {"ref": ref,
            "revision": runtime.inspect(ref)["revision"]}, "settings": {}}
        if name == "text":
            child["initial_state"] = {"text": '[{"id":"b","meta":{"n":2}},{"id":"a","meta":{"n":1}}]'}
        if name == "index":
            child["settings"] = {"path": tagged(["id"])}
        if name == "select":
            child["settings"] = {"path": tagged(["a", "meta", "n"])}
        edits.append({"kind": "add", "child": child})
    for source, target in (("text", "decode"), ("decode", "index"),
                           ("index", "select"), ("select", "encode")):
        edits.append({"kind": "connect", "binding": {
            "source": {"child": source, "port": "value"},
            "target": {"child": target, "port": "input"}, "order": 0, "read": "current"}})
    nodes = command("graph.edit", {"composition": root,
        "expected_revision": runtime.inspect(root)["body"]["graph_revision"],
        "edits": edits})["refs"]
    assert runtime.evaluate({"node": nodes["encode"], "port": "value"})["value"] == {
        "kind": "text", "value": "1"}
    args = {"target": {"node": nodes["index"], "port": "run"},
        "expected_definition": runtime.inspect(nodes["index"])["body"]["definition"]["revision"],
        "inputs": {}, "parent": None}
    identity = uuid4().hex
    receipt = command("execution.submit", args, identity)
    request = {"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"}
    saved = runtime.read(request)
    assert saved["value"]["value"]["a"] == {"id": "a", "meta": {"n": 1}}
    command("state.compare_set", {"instance": nodes["text"],
        "expected_revision": runtime.inspect(nodes["text"])["body"]["state_revision"],
        "value": {"text": '[{"id":"a","meta":{"n":9}}]'}})
    assert runtime.evaluate({"node": nodes["encode"], "port": "value"})["value"]["value"] == "9"
    assert runtime.read(request) == saved

with open_workspace("index-workspace") as runtime:
    assert runtime.read(request) == saved
    assert runtime.invoke({"id": identity, "op": "execution.submit", "args": args}) == receipt
```

`index_definition(code)` declares empty object state, no defaults, pure behavior,
`effects: []`, required one-cardinality `input` and `path` value inputs, a `value`
output and a one-cardinality `run` action with null schema. It uses the existing
generic tagged JSON input/output and Select path schemas. Declaration construction
does not register, read, publish or evaluate anything.

Publication, placement, wiring, edits and preview create zero executions and
do not run value-connected consumers. Deliberate `execution.submit` retains exact
input Observations, consumed state/definition revisions, code identity and topology.
Saved output remains unchanged after upstream edits, close/reopen and replay of
the accepted command. Saved reads and replay do not call leaves or cause effects.

Missing inputs and wrong tags fail before admission. A well-tagged duplicate or
other semantic failure can be accepted locally but retains `status: failed`,
null outputs and the original consumed inputs. Inspect the execution's error;
saved-output reads return `execution_unsuccessful`. Correct the upstream Text
with `state.compare_set` (as above), then submit with a **fresh command ID**.
The failed occurrence remains unchanged. Replaying its original ID returns its
original receipt; changing arguments under that ID returns `command_conflict`.

## Verification

Build and install the candidate wheel into a separate temporary target using
`python -m pip wheel --no-deps --no-build-isolation --wheel-dir <wheels> <source>`
and `python -m pip install --no-deps --target <target> <wheel>`. Keep builds and
installs outside the shared dependency environment. Set `PYTHONPATH` to that
target, then run from the checkout with the configured interpreter:

```text
python -B -m pytest -q -p no:cacheprovider tests/test_json_index.py tests/test_manifest_id_conflicts.py
```

The suite refuses source-tree execution, verifies installed candidate source-byte
equality and artifact identity, publishes real FileStore captures, and exercises
complete validation, literal keys/types, independent SQLite readback, editable
composition, capture, duplicate correction, oversized output and reopen/replay.
The manifest scenario uses loopback HTTP for preview and readback and an
explicit Runtime with a scripted provider for gated submissions, not a live service.
