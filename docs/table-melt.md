# Prepare long-form report records

Use `plaina.table_melt.melt_records(records, id_columns, value_columns)` to
expand supplied wide records into ordered `{id, column, value}` records. Each
input row produces one output per selected value column, in the caller's column
order. Names are literal top-level fields, including empty or dotted names.

```python
from plaina.table_melt import melt_records

records = [{"name": "Ada", "q1": 2, "q2": 3},
           {"name": "Lin", "q1": None, "q2": 4}]
assert melt_records(records, ["name"], ["q2", "q1"]) == [
    {"id": {"name": "Ada"}, "column": "q2", "value": 3},
    {"id": {"name": "Ada"}, "column": "q1", "value": 2},
    {"id": {"name": "Lin"}, "column": "q2", "value": 4},
    {"id": {"name": "Lin"}, "column": "q1", "value": None},
]
assert melt_records(records, [], ["q1"])[0] == {"id": {}, "column": "q1", "value": 2}
assert melt_records(records, ["name"], []) == []
```

Selected cells remain complete typed JSON: null, booleans, integers, finite
floats, strings, arrays and objects. Reference-shaped objects remain literal
data. No reference is read, path traversed, value coerced, missing field filled
or row sorted. Returned containers are independent of the caller and of other
output cells, including repeated identifiers.

## Node interface and limits

`melt_definition(code)` returns a detached ordinary Python leaf and sets its
entrypoint to `execute_melt`. It has empty object state, no defaults, pure
behavior and `effects=[]`. Publish it through `definition.put` with a real
source capture and matching source and installed-wheel artifact digests.

| Port | Direction/mode | Cardinality | Schema |
| --- | --- | --- | --- |
| `input` | in/value | one, required | generic tagged JSON records |
| `id_columns` | in/value | one, required | generic tagged JSON names |
| `value_columns` | in/value | one, required | generic tagged JSON names |
| `run` | in/action | one | null |
| `value` | out/value | one | generic tagged JSON long report |

For example, settings `{"id_columns":{"kind":"json","value":["name"]},
"value_columns":{"kind":"json","value":["q2","q1"]}}` supply both selections.
The retained ABI receives an Observation `{value: <tagged Value>, sources: [...]}`
for each value input and returns `{"value":{"kind":"json","value":[...]}}`.

Limits are inclusive: 1024 built-in object records, 256 unique strict Unicode
names per column list, disjoint id/value names, and 1024 output records. Empty
id columns emit `{}`. Empty records or empty value columns produce `[]` only
after validation, including existence of selected id fields in supplied rows.

Every original field is validated, including unselected fields and later rows.
The **combined tagged request** is
`{"input":<JSON Value>,"id_columns":<JSON Value>,"value_columns":<JSON Value>}`.
It and the complete tagged result each use public serialization
`Limits(max_bytes=65536, max_depth=16, max_values=16384)`. Escaping, envelopes,
object keys and repeated identifiers count. Output count is checked before
expansion. Runtime Observation/provenance and retention budgets remain separate.

Errors contain no payloads: `invalid_command` for unsupported values, subclasses,
cycles or nonfinite numbers; `invalid_utf8` for invalid Unicode; `size_limit` for
budget overflow; `invalid_selection` for duplicate/overlapping names or a missing
field. A missing field differs from an explicit null. No partial report is returned.

## Publish, preview, retain and recover

This public installed-package example composes **Text → Decode JSON → Melt →
Select(path=[0,"column"]) → Encode JSON**, yielding the text `"q2"` including
the JSON quotes. Run it with an installed wheel, not an editable/source import.
The complete long report is retained separately by explicitly running Melt.

```python
import hashlib
import importlib
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from plaina.definitions import text_definition
from plaina.node_library import node_definition
from plaina.runtime import open_workspace
from plaina.table_melt import melt_definition


def accepted(runtime, operation, args):
    result = runtime.invoke({"id": uuid4().hex, "op": operation, "args": args})
    assert result["error"] is None, result
    return result["refs"]


def publish(runtime, root, module_name, builder):
    path = Path(importlib.import_module(module_name).__file__).resolve()
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None, "Use an installed wheel"
    file = accepted(runtime, "file.reference", {"owner": root, "path": str(path)})["file"]
    capture = accepted(runtime, "source.capture", {"file": file})["capture"]
    code = {"source": capture, "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}
    ref = accepted(runtime, "definition.put", {"body": builder(code)})["definition"]
    return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}


def run_request(runtime, node):
    return {"id": uuid4().hex, "op": "execution.submit", "args": {
        "target": {"node": node, "port": "run"}, "inputs": {}, "parent": None,
        "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"]}}


def output_request(receipt):
    return {"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"}


def revise(runtime, node, source):
    accepted(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"],
        "value": {"text": source}})


with TemporaryDirectory() as directory:
    with open_workspace(directory) as runtime:
        root = accepted(runtime, "composition.create", {"name": "Long report"})["composition"]
        declared = {
            "text": publish(runtime, root, "plaina.text", text_definition),
            "decode": publish(runtime, root, "plaina.node_library", lambda c: node_definition(c, "decode_json")),
            "melt": publish(runtime, root, "plaina.table_melt", melt_definition),
            "select": publish(runtime, root, "plaina.node_library", lambda c: node_definition(c, "select")),
            "encode": publish(runtime, root, "plaina.node_library", lambda c: node_definition(c, "encode_json")),
        }
        source = '[{"name":"Ada","q1":2,"q2":3},{"name":"Lin","q1":null,"q2":4}]'
        settings = {"melt": {"id_columns": {"kind": "json", "value": ["name"]},
                              "value_columns": {"kind": "json", "value": ["q2", "q1"]}},
                    "select": {"path": {"kind": "json", "value": [0, "column"]}}}
        edits = [{"kind": "add", "child": {"key": key, "definition": definition,
                  "settings": settings.get(key, {}),
                  **({"initial_state": {"text": source}} if key == "text" else {})}}
                 for key, definition in declared.items()]
        for producer, consumer in [("text", "decode"), ("decode", "melt"),
                                   ("melt", "select"), ("select", "encode")]:
            edits.append({"kind": "connect", "binding": {
                "source": {"child": producer, "port": "value"},
                "target": {"child": consumer, "port": "input"}, "order": 0, "read": "current"}})
        nodes = accepted(runtime, "graph.edit", {"composition": root,
            "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": edits})
        # Construction, connection and preview submit no occurrences.
        assert runtime.evaluate({"node": nodes["encode"], "port": "value"})["value"] == {
            "kind": "text", "value": '"q2"'}
        submitted = run_request(runtime, nodes["melt"])
        original = runtime.invoke(submitted)
        assert original["error"] is None
        retained = runtime.read(output_request(original))
        assert retained["value"]["value"] == [
            {"id": {"name": "Ada"}, "column": "q2", "value": 3},
            {"id": {"name": "Ada"}, "column": "q1", "value": 2},
            {"id": {"name": "Lin"}, "column": "q2", "value": 4},
            {"id": {"name": "Lin"}, "column": "q1", "value": None},
        ]
        # Missing a later field is admitted, then fails semantically with no output.
        revise(runtime, nodes["text"], '[{"name":"Ada","q1":2,"q2":3},{"name":"Lin","q2":4}]')
        failed_request = run_request(runtime, nodes["melt"])
        failed = runtime.invoke(failed_request)
        assert failed["error"] is None
        failure = runtime.inspect(failed["refs"]["execution"])["body"]
        assert failure["status"] == "failed" and failure["outputs"] is None
        assert failure["error"]["code"] == "invalid_selection"
        revise(runtime, nodes["text"], source)
        corrected = runtime.invoke(run_request(runtime, nodes["melt"]))
        assert runtime.read(output_request(corrected))["value"] == retained["value"]
    with open_workspace(directory) as runtime:
        assert runtime.read(output_request(original)) == retained
        assert runtime.inspect(failed["refs"]["execution"])["body"] == failure
        assert runtime.read(output_request(failed))["error"]["code"] == "execution_unsuccessful"
        assert runtime.invoke(submitted) == original
        assert runtime.invoke(failed_request) == failed
```

Admission refusal (for example, an absent required input) returns a rejected
receipt and creates no occurrence. Semantic failure after admission retains the
exact inputs and error with null outputs. Correct the producer with
`state.compare_set` and use a fresh command id to run corrected data. Replaying
the old command returns its original receipt. Saved-output reads and exact
command replay after reopening evaluate no producers and repeat no effects.
Changing the producer does not rewrite earlier output, state revisions, failed
occurrences or source/artifact pins. Only explicit submission runs a connected
effectful consumer; preview and Melt Run do not activate that consumer.
