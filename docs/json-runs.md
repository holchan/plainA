# Adjacent JSON observation runs

`plaina.json_runs.runs_of_values(values)` summarizes each maximal contiguous run
of structurally equal values. It preserves the first complete value in each run,
its zero-based `start`, and its `count`. A later repeated value starts a new run:

```json
[{"value":"a","start":0,"count":2},{"value":"b","start":2,"count":1},{"value":"a","start":3,"count":1}]
```

That is the result for `["a","a","b","a"]`; an empty array returns `[]`.
Objects compare independently of key insertion order, retaining the first
object's authored order. Arrays compare in order. Built-in scalar types remain
distinct (`false`, `0`, `0.0`), as do positive and negative floating zero,
including inside containers. JSON-shaped references remain literal data.
Returned containers are independent of the input and of other output runs.

Supply a built-in JSON list of at most 1024 members. The entire combined tagged
request, `{"input":{"kind":"json","value":values}}`, is validated before any
comparison. The complete tagged result, `{"kind":"json","value":runs}`, is
validated before success, including every run wrapper. Each envelope is limited
to 65536 UTF-8 bytes, 16 container levels and 16384 value occurrences. Escapes,
object keys and punctuation count. Up to 1024 runs are possible, but wrapper
expansion can exceed the byte or value budget even when the request fits.
Both envelopes add three container levels around each member, leaving up to
13 levels for the member itself, including mixed arrays and objects. A run
record replaces the outer request object in that depth count; wrapper expansion
alone does not increase depth. There is no partial result or truncation.

Cycles, subclasses, unsupported values, invalid keys and nonfinite numbers raise
payload-free `ApiError` records with code `invalid_command`. Invalid Unicode uses
`invalid_utf8`; count or serialization-budget overflow uses `size_limit`. Invalid
later members reject the whole list even after a long duplicate run. This leaf
has no selection operand; the separate Select node owns path validation. Runtime
Observation and provenance budgets are unchanged and apply separately.

`runs_definition(code)` returns a detached ordinary pure Python declaration with
empty defaults/state and `effects=[]`. It declares one required generic tagged
JSON value input `input`, one null action `run`, and one generic tagged JSON
value output `value`. Its retained entrypoint is `execute_runs(context, inputs)`.
Construction does not publish, register or execute anything.

The following public-API example was executed against the candidate's isolated
installed wheel. Save the Python block as a script and run it in an empty scratch
directory with that installed package available. It builds this editable graph:

```text
Text -> Decode JSON -> Runs -> Select(path=[2,"start"]) -> Encode JSON
```

```python
import hashlib
from pathlib import Path
import uuid

from plaina import json_runs, node_library, text
from plaina.definitions import text_definition
from plaina.runtime import open_workspace


def invoke(runtime, op, args, identity=None):
    receipt = runtime.invoke({"id": identity or uuid.uuid4().hex,
                              "op": op, "args": args})
    assert receipt["error"] is None, receipt
    return receipt


def output(receipt):
    return {"kind": "execution_output", "execution": receipt["refs"]["execution"],
            "port": "value"}


with open_workspace("runs-workspace") as runtime:
    root = invoke(runtime, "composition.create", {"name": "Observation runs"})["refs"]["composition"]
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None, "Use an installed wheel"

    def capture(module):
        data = Path(module.__file__).read_bytes()
        file = invoke(runtime, "file.create", {"owner": root,
            "relative_path": Path(module.__file__).name, "content": data.decode("utf-8"),
            "encoding": "utf-8", "immutable": True})["refs"]["file"]
        source = invoke(runtime, "source.capture", {"file": file})["refs"]["capture"]
        return {"source": source, "sha256": hashlib.sha256(data).hexdigest(),
                "artifact_sha256": artifact, "entrypoint": "unused"}

    def put(body):
        ref = invoke(runtime, "definition.put", {"body": body})["refs"]["definition"]
        return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}

    library_code = capture(node_library)
    definitions = {
        "text": put(text_definition(capture(text))),
        "decode": put(node_library.node_definition(library_code, "decode_json")),
        "runs": put(json_runs.runs_definition(capture(json_runs))),
        "select": put(node_library.node_definition(library_code, "select")),
        "encode": put(node_library.node_definition(library_code, "encode_json")),
    }
    edits = []
    for key, definition in definitions.items():
        child = {"key": key, "definition": definition, "settings": {}}
        if key == "text":
            child["initial_state"] = {"text": '["a","a","b","a"]'}
        if key == "select":
            child["settings"] = {"path": {"kind": "json", "value": [2, "start"]}}
        edits.append({"kind": "add", "child": child})
    for source, target in zip(definitions, list(definitions)[1:]):
        edits.append({"kind": "connect", "binding": {
            "source": {"child": source, "port": "value"},
            "target": {"child": target, "port": "input"},
            "order": 0, "read": "current"}})
    refs = invoke(runtime, "graph.edit", {"composition": root,
        "expected_revision": runtime.inspect(root)["body"]["graph_revision"],
        "edits": edits})["refs"]
    assert runtime.evaluate({"node": refs["encode"], "port": "value"})["value"] == {
        "kind": "text", "value": "3"}
    args = {"target": {"node": refs["runs"], "port": "run"},
            "expected_definition": definitions["runs"]["revision"], "inputs": {}, "parent": None}
    retained = invoke(runtime, "execution.submit", args, "original-runs")
    saved = runtime.read(output(retained))

    def change(document):
        invoke(runtime, "state.compare_set", {"instance": refs["text"],
            "expected_revision": runtime.inspect(refs["text"])["body"]["state_revision"],
            "value": {"text": document}})

    change('["a","a","b","b"]')
    selection = runtime.evaluate({"node": refs["select"], "port": "value"})
    assert selection["error"]["code"] == "invalid_index"
    revised = invoke(runtime, "execution.submit", args, "revised-runs")
    assert runtime.read(output(revised))["value"]["value"] == [
        {"value": "a", "start": 0, "count": 2}, {"value": "b", "start": 2, "count": 2}]
    assert runtime.read(output(retained)) == saved
    change('"not an array"')
    failed = invoke(runtime, "execution.submit", args, "failed-runs")
    failure = runtime.inspect(failed["refs"]["execution"])["body"]
    assert failure["status"] == "failed" and failure["outputs"] is None
    assert failure["error"]["code"] == "invalid_command"
    change('["a","a","b","a"]')
    corrected = invoke(runtime, "execution.submit", args, "corrected-runs")
    assert runtime.read(output(corrected))["value"] == saved["value"]

with open_workspace("runs-workspace") as reopened:
    assert reopened.read(output(retained)) == saved
    assert reopened.inspect(failed["refs"]["execution"])["body"] == failure
    assert invoke(reopened, "execution.submit", args, "original-runs") == retained
print("Retained runs, corrected failure and replay verified")
```

Placement, wiring, producer edits and repeated preview create no occurrences or
connected effects. Explicit Run retains exact inputs, consumed state/definition
revisions, pinned code and the literal output. Changing the last value affects
fresh commands only. Select reports `invalid_index` because the revised list has
only two runs. To report the second run's start, set the path to `[1,"start"]`.
The original Runs capture still contains all three runs.

Malformed upstream JSON refuses admission without creating a Runs occurrence.
A decoded scalar or an oversized Runs result is admitted and retained as a
failed occurrence with null outputs. Inspect its error, correct the producer
with `state.compare_set`, and submit a fresh command ID. Preserve the earlier
failure as evidence. Saved-output reads and exact command replay after reopen
never reevaluate producers or activate connected sinks. Source digest and host
artifact mismatches refuse code publication; supply the matching captured source
and installed artifact rather than bypassing these checks.
