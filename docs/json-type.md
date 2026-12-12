# Inspect a literal JSON type

`plaina.json_type.value_type(value)` validates a complete JSON value and returns
one string: `null`, `boolean`, `integer`, `number`, `string`, `array` or `object`.
`number` denotes a finite Python float; bool is never classified as integer.
For example, `False`, `0` and `0.0` yield `boolean`, `integer` and `number`.
Reference-shaped dictionaries remain ordinary objects. No references are read,
members selected, strings decoded, or values coerced by this operation.

`type_definition(code)` returns a detached ordinary node declaration using a
caller-retained Python source capture. Its required `input` is generic tagged
JSON, `run` is one null-schema action, and `value` is tagged Text. The node is
pure, has `effects=[]`, empty state and no defaults. `execute_type(context,
inputs)` consumes Runtime Observations and returns `{"value": {"kind": "text",
"value": label}}`. Ports match the existing node-library schemas exactly, so
Text → Decode JSON → Type → Template is an ordinary editable composition.
The label can instead supply an equality gate; inspecting it never plays a
gated action. Construction, publication, wiring, editing and preview create no
execution occurrence or external effect. Explicit submission retains a result.

The public serialization codec validates and detaches `{"value": value}` before
classification, including every nested or later member. Its inclusive limits
are 65,536 UTF-8 bytes, 16 container levels and 16,384 value occurrences (keys
count too). The request envelope consumes budget: a string of 65,524 ASCII
characters, 15 nested arrays around a scalar, or an array of 16,381 zeroes fits;
one more character, array level or element respectively refuses. The complete
tagged Text result is also validated under these limits. Runtime budgets remain
unchanged and may impose additional constraints.

Unsupported Python values/subclasses, cycles and nonfinite numbers raise a
sanitized `ApiError` with code `invalid_command`; malformed Unicode uses
`invalid_utf8`, and resource limits use `size_limit`. No partial label is returned.
Errors use the fixed message `JSON type inspection rejected the request` and
contain no supplied payload. Missing/wrong port inputs can be refused by Runtime
before an occurrence exists. A failure during an accepted run retains inputs
and failure evidence, with no outputs.

## Executable composition and correction

With a plainA wheel installed in a dedicated target or environment, save this
block as `inspect_type.py` and run `python inspect_type.py` using that installation.
It uses an isolated temporary workspace, captures actual installed source through
FileStore commands, previews `boolean`, retains one run, deliberately exceeds
the leaf's byte budget, then corrects the editable Text with a fresh command ID.
The old failure and original success remain unchanged after reopening.

```python
from pathlib import Path
import hashlib
import importlib
import tempfile
import uuid

from plaina import json_type, node_library
from plaina.definitions import text_definition
from plaina.runtime import open_workspace


def command(runtime, op, args):
    receipt = runtime.invoke({"id": uuid.uuid4().hex, "op": op, "args": args})
    assert receipt["error"] is None, receipt
    return receipt["refs"]


def publish(runtime, root, module, factory):
    path = Path(module.__file__).resolve()
    file = command(runtime, "file.reference", {"owner": root, "path": str(path)})["file"]
    capture = command(runtime, "source.capture", {"file": file})["capture"]
    code = {"source": capture, "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "artifact_sha256": runtime.describe()["artifact_sha256"], "entrypoint": "unused"}
    assert code["artifact_sha256"] is not None, "Use an installed wheel"
    ref = command(runtime, "definition.put", {"body": factory(code)})["definition"]
    return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}


def play(runtime, node):
    return command(runtime, "execution.submit", {
        "target": {"node": node, "port": "run"}, "inputs": {}, "parent": None,
        "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"]})["execution"]


def output(runtime, execution):
    return runtime.read({"kind": "execution_output", "execution": execution, "port": "value"})


def change_text(runtime, node, document):
    command(runtime, "state.compare_set", {"instance": node,
        "expected_revision": runtime.inspect(node)["body"]["state_revision"],
        "value": {"text": document}})


with tempfile.TemporaryDirectory(prefix="inspect-json-type-") as directory:
    with open_workspace(directory) as runtime:
        root = command(runtime, "composition.create", {"name": "Inspect type"})["composition"]
        text = importlib.import_module("plaina.text")
        definitions = {
            "source": publish(runtime, root, text, text_definition),
            "decode": publish(runtime, root, node_library,
                lambda code: node_library.node_definition(code, "decode_json")),
            "type": publish(runtime, root, json_type, json_type.type_definition),
            "report": publish(runtime, root, text, lambda code: text_definition(code, "template"))}
        additions = [{"kind": "add", "child": {"key": key, "definition": definition,
            "settings": {"values": {"kind": "json", "value": {}}} if key == "report" else {},
            **({"initial_state": {"text": "false"}} if key == "source" else {})}}
            for key, definition in definitions.items()]
        bindings = [{"kind": "connect", "binding": {
            "source": {"child": source, "port": "value"},
            "target": {"child": target, "port": port}, "order": 0, "read": "current"}}
            for source, target, port in [("source", "decode", "input"),
                ("decode", "type", "input"), ("type", "report", "pattern")]]
        nodes = command(runtime, "graph.edit", {"composition": root,
            "expected_revision": runtime.inspect(root)["body"]["graph_revision"],
            "edits": additions + bindings})
        assert runtime.evaluate({"node": nodes["report"], "port": "value"})["value"] == {
            "kind": "text", "value": "boolean"}
        original = play(runtime, nodes["type"])
        original_output = output(runtime, original)
        change_text(runtime, nodes["source"], '"' + "x" * 65525 + '"')
        failed = play(runtime, nodes["type"])
        failure = runtime.inspect(failed)["body"]
        assert failure["status"] == "failed" and failure["outputs"] is None
        assert failure["error"]["code"] == "size_limit"
        change_text(runtime, nodes["source"], "{}")
        corrected = play(runtime, nodes["type"])
        assert output(runtime, corrected)["value"] == {"kind": "text", "value": "object"}
    with open_workspace(directory) as runtime:
        assert output(runtime, original) == original_output
        assert runtime.inspect(failed)["body"] == failure
        assert output(runtime, failed)["error"]["code"] == "execution_unsuccessful"
        assert output(runtime, corrected)["value"]["value"] == "object"
        print("boolean; retained size_limit failure; corrected object")
```

Accepted command replay and saved-output reads return historical evidence without
reevaluating code. To correct a failed input, edit the Text and submit a fresh
command ID; replaying the old ID retrieves its old receipt. Adopting a new retained
code definition affects fresh runs, preserving prior inputs, code and results.

## Verify the installed candidate

From the checkout, using the configured dependency interpreter, run:

```powershell
python -B tests/test_json_type.py
```

The bootstrap copies source into scratch storage, builds a wheel, installs only
into a temporary target, and runs `python -m pytest tests/test_json_type.py -q`
with that target on `PYTHONPATH`. It checks installed source identity, real source
publication, exact consumed observations/revisions, limits, edits, replay,
reopen, correction and this executable example. It never installs into the shared
dependency environment.
