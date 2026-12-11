# Inspect and reconstruct JSON objects

Use **Entries** to inspect an object whose member names were unknown when you
authored the graph. Use **From entries** to turn an explicitly supplied, possibly
edited entry list into an object. Both are ordinary pure nodes in
`plaina.json_entries`; neither reads references nor activates another node.

`object_entries(value)` accepts a built-in `dict` with at most 1024 members.
It returns a built-in list of records containing exactly `key` and `value`, sorted
by the key's Unicode code points. Keys are strict Unicode strings: no surrogate
code points, normalization, case folding, path parsing or numeric interpretation.
For example, `"10"` sorts before `"2"`, and `"e\u0301"` differs from `"é"`.

The supplied JSON object

```json
{"z":null,"a/b":{"n":-0.0},"__proto__":false}
```

produces exactly this entry list:

```json
[{"key":"__proto__","value":false},{"key":"a/b","value":{"n":-0.0}},{"key":"z","value":null}]
```

`object_from_entries(entries)` accepts a built-in list of at most 1024 built-in
records, each with exactly `key` and `value`. It reconstructs a detached object
using the literal supplied keys. Every duplicate decoded key is refused, even in
a later row and even if its value agrees. Thus decoded keys `"a"` and `"\u0061"`
are duplicates. Reconstruction promises member/value equality, not object
insertion order, original escape spelling or formatting. Empty inputs produce
`[]` and `{}`, respectively.

Complete nested arrays and objects, nulls, booleans, integer/float distinctions
and floating-point zero signs survive. A value such as `{"$ref":"missing/source"}`
stays ordinary JSON data. Inputs and results are detached: changing a caller's
input, a returned value or a declaration cannot edit another observation.

## Ports, publication and composition

Create declarations with `entries_definition(code, "entries")` or
`entries_definition(code, "from_entries")`. The supplied Code is detached and only
its `entrypoint` changes to `execute_entries` or `execute_from_entries`. The factory
does no registration, source reading or evaluation. Publish its returned body
through `definition.put` using an actual retained capture of `json_entries.py`,
its source SHA-256 and the installed artifact identity from `describe()`.
The public Runtime verifies source integrity and artifact identity at publication.

Both declarations have empty state, no defaults, pure behavior and `effects=[]`:

| Port | Direction/mode | Cardinality | Value |
| --- | --- | --- | --- |
| `input` | input/value | one, required | `{"kind":"json","value":...}` |
| `run` | input/action | one | null occurrence |
| `value` | output/value | one | `{"kind":"json","value":...}` |

The tagged envelope has exactly `kind` and `value`. The JSON payload schema is
generic and structurally matches existing Decode JSON, Select and Encode JSON
ports. Object and row shape are checked when conversion consumes the value.
For direct leaf ABI calls, `inputs["input"]` is an Observation, for example
`{"value":{"kind":"json","value":{"x":false}},"sources":[]}`. The leaf returns
`{"value":{"kind":"json","value":[{"key":"x","value":false}]}}`;
Runtime adds consumed evidence and the definition source to the output Observation.

Connect Text `value` → Decode JSON `input` → Entries `input`. Entries `value` can
feed Select `input`, with Select setting
`{"path":{"kind":"json","value":[1,"value","n"]}}`; the example above selects
the float `-0.0`. Entries `value` can also feed Encode JSON to inspect the complete
list, or feed From entries → Encode JSON to reconstruct and inspect the object.
To edit rows, supply the edited list explicitly through another Text → Decode JSON
or an ordinary state-bearing JSON producer. Editing a preview is not a state edit.

## Preview, retain, read and correct

Placement, wiring, upstream state edits and `evaluate()` preview create no
occurrences. An explicit `execution.submit` targeting one conversion's `run`
retains only that operation's output and ordered consumed state/definition/source
evidence. Connected Select, Encode JSON, From entries and sink nodes stay inactive.
Their current values remain available for a separate preview or explicit run.

The following example runs against an installed wheel. Call `demo()` with a new
scratch workspace directory. It publishes actual installed source bytes, composes
the nodes, retains an entry list, changes the Text state, retains a fresh result
and checks the original after a real close/reopen.

```python
import hashlib
import importlib
from itertools import count
from pathlib import Path

from plaina.definitions import text_definition
from plaina.json_entries import entries_definition
from plaina.node_library import node_definition
from plaina.runtime import open_workspace


def demo(workspace):
    ids = count()

    def invoke(runtime, op, args):
        receipt = runtime.invoke({"id": "edit-" + str(next(ids)), "op": op, "args": args})
        assert receipt["error"] is None, receipt
        return receipt["refs"]

    def publish(runtime, root, module, factory, operation):
        source = Path(importlib.import_module(module).__file__).resolve()
        file = invoke(runtime, "file.reference", {"owner": root, "path": str(source)})["file"]
        capture = invoke(runtime, "source.capture", {"file": file})["capture"]
        code = {"source": capture, "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
                "artifact_sha256": runtime.describe()["artifact_sha256"], "entrypoint": "unused"}
        assert code["artifact_sha256"] is not None
        ref = invoke(runtime, "definition.put", {"body": factory(code, operation)})["definition"]
        return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}

    with open_workspace(workspace) as runtime:
        root = invoke(runtime, "composition.create", {"name": "Object inspection"})["composition"]
        definitions = {
            "text": publish(runtime, root, "plaina.text", text_definition, "text"),
            "decode": publish(runtime, root, "plaina.node_library", node_definition, "decode_json"),
            "entries": publish(runtime, root, "plaina.json_entries", entries_definition, "entries"),
            "from": publish(runtime, root, "plaina.json_entries", entries_definition, "from_entries"),
            "select": publish(runtime, root, "plaina.node_library", node_definition, "select"),
            "encode": publish(runtime, root, "plaina.node_library", node_definition, "encode_json")}
        edits = []
        for key, definition in definitions.items():
            child = {"key": key, "definition": definition, "settings": {}}
            if key == "text":
                child["initial_state"] = {"text": '{"z":null,"a/b":{"n":-0.0},"__proto__":false}'}
            if key == "select":
                child["settings"] = {"path": {"kind": "json", "value": [1, "value", "n"]}}
            edits.append({"kind": "add", "child": child})
        for source, target in [("text", "decode"), ("decode", "entries"),
                               ("entries", "select"), ("entries", "from"), ("from", "encode")]:
            edits.append({"kind": "connect", "binding": {
                "source": {"child": source, "port": "value"},
                "target": {"child": target, "port": "input"}, "order": 0, "read": "current"}})
        nodes = invoke(runtime, "graph.edit", {"composition": root,
            "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": edits})
        assert runtime.evaluate({"node": nodes["select"], "port": "value"})["value"] == {
            "kind": "json", "value": -0.0}
        request = {"id": "capture-original", "op": "execution.submit", "args": {
            "target": {"node": nodes["entries"], "port": "run"},
            "expected_definition": definitions["entries"]["revision"], "inputs": {}, "parent": None}}
        receipt = runtime.invoke(request)
        assert receipt["error"] is None
        assert runtime.inspect(receipt["refs"]["execution"])["body"]["status"] == "succeeded"
        read = {"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"}
        original = runtime.read(read)
        assert original["value"] == {"kind": "json", "value": [
            {"key": "__proto__", "value": False}, {"key": "a/b", "value": {"n": -0.0}},
            {"key": "z", "value": None}]}
        invoke(runtime, "state.compare_set", {"instance": nodes["text"],
            "expected_revision": runtime.inspect(nodes["text"])["body"]["state_revision"],
            "value": {"text": '{"edited":false}'}})
        assert runtime.evaluate({"node": nodes["entries"], "port": "value"})["value"] == {
            "kind": "json", "value": [{"key": "edited", "value": False}]}
        fresh = runtime.invoke({**request, "id": "capture-edited"})
        assert fresh["error"] is None
        assert runtime.read({**read, "execution": fresh["refs"]["execution"]})["value"] == {
            "kind": "json", "value": [{"key": "edited", "value": False}]}
    with open_workspace(workspace) as runtime:
        assert runtime.read(read) == original
        assert runtime.invoke(request) == receipt
```

Saved-output reads and accepted-command replay do no conversion evaluation and
create no occurrences or sink effects. Reusing an ID for changed arguments returns
`command_conflict`. A later deliberate capture needs a new command ID. Retained
evidence and values survive edits and workspace reopen unchanged.

Missing inputs and malformed/wrong tags fail at Runtime admission, before a
conversion occurrence exists. A correctly tagged scalar for Entries, malformed
entry row or duplicate key for From entries can be admitted locally, then produces
a **failed** occurrence with null outputs. Check occurrence status, not just an
accepted receipt. The preview exposes the same conversion failure. Reading a failed
output returns `execution_unsuccessful`. Correct the connected producer using
`state.compare_set` and submit a fresh ID; the old failure remains inspectable
after reopen. A failure in upstream resolution can itself refuse admission.

## Limits and errors

Both helpers validate and detach the complete input payload and the complete
tagged result using public strict serialization with
`Limits(max_bytes=65536, max_depth=16, max_values=16384)`. Counts include nested
values and object keys. The result's tag, entry list and row wrappers consume
budget too, so an admitted input can exceed a result budget. The 1024 member/row
limit is inclusive. Runtime Observation and retention bounds remain unchanged.
No failure returns a truncated or partially reconstructed result.

Unsupported types, subclasses, cycles, nonfinite numbers, malformed shapes and
duplicate keys raise payload-free `ApiError` with code `invalid_command`.
Invalid Unicode uses `invalid_utf8`; member/row, byte, depth, value-count and
numeric-conversion excess use `size_limit`. These codes already belong to Runtime's
retained Error vocabulary, so failed runs preserve them without a private error
format. Source digest and installed artifact failures retain Runtime's ordinary
`integrity_error` and `invalid_version` publication refusals.

See [node library](node-library.md), [serialization](serialization.md) and
[runtime](runtime.md) for the surrounding public interfaces.
