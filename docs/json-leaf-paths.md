# Terminal JSON paths

Use `plaina.json_leaf_paths.leaf_paths(value)` to inspect every scalar or empty
container in a supplied JSON value. Each result is a record with exactly `path`
and `value`. For example:

```python
from plaina.json_leaf_paths import leaf_paths

assert leaf_paths({"b": [None, {"x": False}], "a": [], "c": {}}) == [
    {"path": ["a"], "value": []},
    {"path": ["b", 0], "value": None},
    {"path": ["b", 1, "x"], "value": False},
    {"path": ["c"], "value": {}}]
assert leaf_paths(False) == [{"path": [], "value": False}]
assert leaf_paths({}) == [{"path": [], "value": {}}]
```

Objects are traversed recursively in Unicode code-point key order; arrays retain
source index order. Keys remain literal strings, including `""`, `"0"`, `"a/b"`,
`"a.b"` and `"__proto__"`. Array indices are nonnegative built-in integers.
There is no normalization, path-expression evaluation or reference resolution:
`{"$ref":"absent"}` produces the path `["$ref"]` and value `"absent"`.
Null, boolean, integer, float, string and complete empty-container types survive,
including floating-point signed zero. A root terminal has the empty path `[]`.
Inputs, returned paths and repeated empty subobjects are independently detached.

## Retained node interface

`paths_definition(code)` returns an editable declaration; it does no publication,
source reading or evaluation. It detaches Code, sets its entrypoint to
`execute_paths`, and detaches the declaration. This factory has no operation
selector. Publish through `definition.put` using a real FileStore capture of
`json_leaf_paths.py`, the SHA-256 of those source bytes and the installed artifact
identity from `describe()`. Runtime verifies both identities.

The leaf has empty object state, no defaults, pure behavior and `effects=[]`.

| Port | Direction/mode | Cardinality | Value |
| --- | --- | --- | --- |
| `input` | input/value | one, required | `{"kind":"json","value":...}` |
| `run` | input/action | one | null occurrence |
| `value` | output/value | one | `{"kind":"json","value":[{"path":[],"value":...}]}` |

The generic tagged JSON schema matches Decode JSON, Encode JSON, JSON filter and
projection ports. Connect Text `value` → Decode JSON `input` → Paths `input` →
Encode JSON `input` to inspect a complete response. A downstream
[projection](json-projection.md) with literal path `["path"]` extracts paths;
`["value"]` extracts terminal values. A [filter](json-filter.md) can select records
before projection or encoding. These are ordinary replaceable nodes.

The direct leaf ABI consumes an Observation at `inputs["input"]`, for example
`{"value":{"kind":"json","value":false},"sources":[]}`. `execute_paths`
returns `{"value":{"kind":"json","value":[{"path":[],"value":false}]}}`.
Runtime retains the consumed observations and adds definition provenance.

## Explicit runs and recovery

Publication, placement, wiring, producer edits and `evaluate()` preview create no
occurrences and activate no attached effect sink. To retain a result, invoke
`execution.submit` targeting Paths `run`, with the current expected definition,
`inputs={}` for connected inputs and `parent=None`. Inspect the occurrence status:
an accepted receipt alone does not establish a successful transformation.

The following example runs against an installed wheel. Pass `demo` a new scratch
workspace directory. It publishes real source captures, composes Text → Decode
JSON → Paths → Encode JSON, retains a result and verifies it after an upstream
edit and a real close/reopen.

```python
import hashlib
import importlib
from itertools import count
from pathlib import Path

from plaina.definitions import text_definition
from plaina.json_leaf_paths import paths_definition
from plaina.node_library import node_definition
from plaina.runtime import open_workspace


def demo(workspace):
    ids = count()

    def invoke(runtime, op, args):
        receipt = runtime.invoke({"id": "edit-" + str(next(ids)), "op": op, "args": args})
        assert receipt["error"] is None, receipt
        return receipt["refs"]

    def publish(runtime, root, module, factory):
        source = Path(importlib.import_module(module).__file__).resolve()
        file = invoke(runtime, "file.reference", {"owner": root, "path": str(source)})["file"]
        capture = invoke(runtime, "source.capture", {"file": file})["capture"]
        code = {"source": capture, "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
                "artifact_sha256": runtime.describe()["artifact_sha256"], "entrypoint": "unused"}
        assert code["artifact_sha256"] is not None
        ref = invoke(runtime, "definition.put", {"body": factory(code)})["definition"]
        return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}

    with open_workspace(workspace) as runtime:
        root = invoke(runtime, "composition.create", {"name": "Response inspection"})["composition"]
        definitions = {
            "text": publish(runtime, root, "plaina.text", text_definition),
            "decode": publish(runtime, root, "plaina.node_library",
                              lambda code: node_definition(code, "decode_json")),
            "paths": publish(runtime, root, "plaina.json_leaf_paths", paths_definition),
            "encode": publish(runtime, root, "plaina.node_library",
                              lambda code: node_definition(code, "encode_json"))}
        edits = [{"kind": "add", "child": {"key": key, "definition": definition, "settings": {}}}
                 for key, definition in definitions.items()]
        for source, target in [("text", "decode"), ("decode", "paths"), ("paths", "encode")]:
            edits.append({"kind": "connect", "binding": {
                "source": {"child": source, "port": "value"},
                "target": {"child": target, "port": "input"}, "order": 0, "read": "current"}})
        nodes = invoke(runtime, "graph.edit", {"composition": root,
            "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": edits})

        def set_text(document):
            invoke(runtime, "state.compare_set", {"instance": nodes["text"],
                "expected_revision": runtime.inspect(nodes["text"])["body"]["state_revision"],
                "value": {"text": document}})

        set_text('{"b":[null,{"x":false}],"a":[],"c":{}}')
        original = runtime.evaluate({"node": nodes["paths"], "port": "value"})
        request = {"id": "retain-original", "op": "execution.submit", "args": {
            "target": {"node": nodes["paths"], "port": "run"}, "inputs": {}, "parent": None,
            "expected_definition": definitions["paths"]["revision"]}}
        receipt = runtime.invoke(request)
        assert receipt["error"] is None
        assert runtime.inspect(receipt["refs"]["execution"])["body"]["status"] == "succeeded"
        read = {"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"}
        assert runtime.read(read) == original
        set_text('{"edited":false}')
        fresh = runtime.invoke({**request, "id": "retain-edited"})
        assert fresh["error"] is None
        assert runtime.read({**read, "execution": fresh["refs"]["execution"]})["value"] == {
            "kind": "json", "value": [{"path": ["edited"], "value": False}]}
    with open_workspace(workspace) as runtime:
        assert runtime.read(read) == original
        assert runtime.invoke(request) == receipt
```

Accepted-command replay and saved-output reads never reevaluate the leaf or
activate consumers. Reusing an ID with changed arguments returns `command_conflict`.
Submit a fresh ID after an upstream edit; old outputs and source/state/definition
revisions remain retained across reopen.

Missing inputs and wrong tags refuse before admission. A correctly tagged payload
that exceeds the leaf's stricter limits can be admitted, then retains **failed**
status, its consumed observations and null outputs. Reading its output returns
`execution_unsuccessful`. Correct the producer with `state.compare_set` and submit
a fresh command; the failed occurrence remains inspectable after reopen.
Invalid data that Runtime itself cannot persist refuses at its existing boundary.

## Limits and errors

The complete tagged request and complete tagged result both use public strict
serialization with `Limits(max_bytes=65536, max_depth=16, max_values=16384)`.
Object keys and all tag, path and record wrappers consume those budgets. An input
can fit while repeated paths expand the result beyond its byte or value budget.
At most 1024 terminal records are returned, inclusively. Every refusal discards
the complete result; no prefix, coercion or truncation is returned. Runtime's
Observation, execution and persistence budgets remain unchanged.

Unsupported payload families, subclasses, non-string keys (including boolean
keys), cycles, nonfinite numbers and malformed tags raise payload-free
`invalid_command`. Invalid Unicode raises `invalid_utf8`. Byte, nesting, value,
record-count and numeric-conversion excess raise `size_limit`. These are ordinary
Runtime Error codes. Source/artifact mismatches refuse publication with Runtime's
`integrity_error`/`invalid_version`.

See [serialization](serialization.md), [node library](node-library.md) and
[runtime](runtime.md) for the public boundaries.
