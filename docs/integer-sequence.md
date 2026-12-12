# Generate exact batch indices

`plaina.integer_sequence.sequence_values(start, count, step)` returns the generic
JSON list `[start + i*step for i in range(count)]`. For example, `(5, 4, -2)`
returns `[5, 3, 1, -1]`, and `(7, 0, 1)` returns `[]`. Generation creates no queue
items or scheduled work. It is independent of reserved integer divmod semantics.

All three arguments must be exact built-in integers; booleans, floats and
subclasses are rejected. Count is inclusive from zero through 1024. Step must be
nonzero. Both start and step, and every output, have a maximum absolute magnitude
of `2**256 - 1`. Negative starts and steps are supported without floating point
conversion. Count and both endpoint bounds are checked before list allocation.
An empty result still requires valid start and step.

The entire combined helper request and the complete tagged result are validated
and detached through public serialization with
`Limits(max_bytes=65536, max_depth=16, max_values=16384)`. The execute entrypoint
also validates its entire combined Observation input, including unused fields and
source data, before transforming. These limits include keys, envelopes, repeated
values and JSON punctuation. A result with 1024 large integers may exceed the
byte budget even though every integer fits. Runtime observation and cumulative
execution budgets apply unchanged. Inputs must not be mutated during a call.

Failures raise sanitized `ApiError`: `invalid_command` for wrong types, malformed
envelopes, negative count, zero step, unsupported values, cycles and nonfinite
numbers; `invalid_utf8` for malformed Unicode; `size_limit` for integer magnitude,
count, byte, depth, value-count or number-conversion excess. No failure returns a
partial list, truncates data or modifies an earlier result.

`sequence_definition(code)` returns a detached, empty-state pure declaration with
`effects=[]`, no defaults, three required single value inputs (`start`, `count`,
`step`), one null-schema `run` action and one single `value` output. All value
ports use exactly the node library's generic JSON tagged schema, so Decode JSON
can feed any input and Window or Encode JSON can consume the result. The leaf
checks integer semantics after resolution. `execute_sequence` implements the
ordinary Runtime ABI. Construction performs no I/O; publication checks retained
Code source, SHA-256 and installed artifact identity. Publication, wiring, editing
and preview create no occurrence or external effects.

## Compose, retain, correct and reopen

Run the following Python example against an installed candidate wheel in an
isolated environment or target. It uses a fresh temporary workspace and captures
the actual installed module bytes through FileStore. It builds:

```text
Text("5") -> Decode JSON -> Sequence(count=4,step=-2) -> Encode JSON
```

```python
import hashlib
import tempfile
import uuid
from pathlib import Path

import plaina.integer_sequence as sequence
import plaina.node_library as library
import plaina.text as text
from plaina.definitions import text_definition
from plaina.runtime import open_workspace

def command(runtime, operation, args, identity=None):
    receipt = runtime.invoke({"id": identity or uuid.uuid4().hex,
                              "op": operation, "args": args})
    assert receipt["error"] is None, receipt
    return receipt

def publish(runtime, module, factory):
    data = Path(module.__file__).read_bytes()
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None, "Use an installed wheel"
    code = {"source": runtime.sources.retain(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}
    ref = command(runtime, "definition.put", {"body": factory(code)})["refs"]["definition"]
    return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}

def tagged(value):
    return {"kind": "json", "value": value}

def output(receipt):
    return {"kind": "execution_output", "execution": receipt["refs"]["execution"],
            "port": "value"}

with tempfile.TemporaryDirectory() as directory:
    path = Path(directory) / "workspace"
    with open_workspace(path) as runtime:
        root = command(runtime, "composition.create", {"name": "Batch indices"})["refs"]["composition"]
        definitions = {
            "text": publish(runtime, text, text_definition),
            "decode": publish(runtime, library, lambda code: library.node_definition(code, "decode_json")),
            "sequence": publish(runtime, sequence, sequence.sequence_definition),
            "encode": publish(runtime, library, lambda code: library.node_definition(code, "encode_json")),
        }

        def edit(edits):
            return command(runtime, "graph.edit", {"composition": root,
                "expected_revision": runtime.inspect(root)["body"]["graph_revision"],
                "edits": edits})["refs"]

        edits = []
        for key, definition in definitions.items():
            child = {"key": key, "definition": definition, "settings": {}}
            if key == "text":
                child["initial_state"] = {"text": "5"}
            if key == "sequence":
                child["settings"] = {"count": tagged(4), "step": tagged(-2)}
            edits.append({"kind": "add", "child": child})
        nodes = edit(edits)
        edits = []
        for source, target, port in (("text", "decode", "input"),
                                     ("decode", "sequence", "start"),
                                     ("sequence", "encode", "input")):
            edits.append({"kind": "connect", "binding": {
                "source": {"child": source, "port": "value"},
                "target": {"child": target, "port": port}, "order": 0, "read": "current"}})
        edit(edits)
        assert runtime.evaluate({"node": nodes["encode"], "port": "value"})["value"] == {
            "kind": "text", "value": "[5,3,1,-1]"}
        args = {"target": {"node": nodes["sequence"], "port": "run"},
                "expected_definition": definitions["sequence"]["revision"],
                "inputs": {}, "parent": None}
        original = command(runtime, "execution.submit", args, "original")
        saved = runtime.read(output(original))
        assert saved["value"] == tagged([5, 3, 1, -1])

        # An invalid step retains a failed occurrence with no outputs.
        edit([{"kind": "settings", "child": "sequence",
               "settings": {"count": tagged(4), "step": tagged(0)}}])
        failed = command(runtime, "execution.submit", args, "invalid-step")
        failure = runtime.inspect(failed["refs"]["execution"])["body"]
        assert failure["status"] == "failed" and failure["outputs"] is None
        assert failure["error"]["code"] == "invalid_command"
        edit([{"kind": "settings", "child": "sequence",
               "settings": {"count": tagged(4), "step": tagged(-2)}}])
        corrected = command(runtime, "execution.submit", args, "corrected-step")
        assert runtime.read(output(corrected))["value"] == tagged([5, 3, 1, -1])

    with open_workspace(path) as runtime:
        assert runtime.read(output(original)) == saved
        assert runtime.inspect(failed["refs"]["execution"])["body"] == failure
        assert command(runtime, "execution.submit", args, "invalid-step") == failed
        assert runtime.read(output(corrected))["value"] == tagged([5, 3, 1, -1])
```

Inspect each execution's inputs, outputs, status and error. Consumed Text state
and definition revisions are retained in Observation sources; definitions retain
their exact Code capture and digest. An accepted receipt alone does not mean the
transformation succeeded. Use ordinary `state.compare_set` to edit Text and
`graph.edit` settings edits to change count or step. Fresh command IDs consume
those current values; original successes and failures stay unchanged. Replaying
an accepted command ID with identical arguments returns its original receipt,
and reading saved output never reevaluates the current graph. Reusing an ID with
different arguments is a conflict.
