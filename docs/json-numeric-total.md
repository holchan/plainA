# Total a decoded numeric array

`plaina.json_numeric_total.total_values(values)` totals one built-in list of up
to 1024 finite built-in integers or floats. It validates and detaches the whole
`{"values": values}` request before calling public `math_nodes.sum_values`.
The existing many-input Sum node is unchanged.

Arithmetic folds left from integer zero, preserving source order and Python
integer precision: `[]` gives integer `0`, `[2**200,3,-(2**200)]` gives integer
`3`, and `[1e16,1,-1e16]` gives float `0.0`. There is no coercion, sorting,
compensated summation or skipping. A later boolean or an intermediate floating
overflow refuses the entire total, even if later operands would cancel it.

The complete request and complete tagged result each use public serialization
`Limits(max_bytes=65536, max_depth=16, max_values=16384)`, inclusively. Keys and
wrappers count. Invalid later or unused nested data is validated too. Unsupported
types/subclasses, cycles, nonfinite numbers, nonnumeric members and arithmetic
overflow yield sanitized `invalid_command`; malformed Unicode yields
`invalid_utf8`; count, depth, byte, value or decimal-conversion excess yields
`size_limit`. No partial result is returned. Runtime observation and cumulative
execution budgets still apply unchanged.

`total_definition(code)` detaches the supplied Code record and selects
`execute_total`. It declares pure behavior, `effects=[]`, empty object state,
no defaults, one required generic tagged JSON `input`, one null-schema `run`
action and one tagged numeric `value` output, all with cardinality one.
The generic input schema matches Decode JSON and Projection exactly; the output
matches arithmetic numeric inputs. Text uses the existing Text/Decode JSON
schema. Publication verifies actual captured source and installed artifact bytes.
Construction, publication, wiring, editing and preview create no occurrence or
external effect. Explicit `run` retains one result; consumers run only when
deliberately submitted or evaluated.

The following executable example uses an installed wheel. Run it with Python
3.13+ from a temporary directory after installing plainA in an isolated target
or environment. It composes editable Text -> Decode JSON -> Total -> Multiply,
retains a failed total, corrects the ordinary Text producer with a new command
ID, and reads both original records after reopening the workspace.

```python
import hashlib
import importlib
from pathlib import Path
import tempfile
import uuid

from plaina import json_numeric_total, math_nodes, node_library
from plaina.definitions import text_definition
from plaina.runtime import open_workspace

def command(runtime, operation, args):
    receipt = runtime.invoke({"id": uuid.uuid4().hex, "op": operation, "args": args})
    assert receipt["error"] is None, receipt
    return receipt

def definition(runtime, root, module, factory):
    path = Path(module.__file__).resolve()
    data = path.read_bytes()
    file = command(runtime, "file.reference", {"owner": root, "path": str(path)})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None, "Use an installed wheel"
    body = factory({"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
                    "artifact_sha256": artifact, "entrypoint": "unused"})
    ref = command(runtime, "definition.put", {"body": body})["refs"]["definition"]
    return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}

def submit(runtime, node, revision, identity):
    return runtime.invoke({
        "id": identity, "op": "execution.submit", "args": {
            "target": {"node": node, "port": "run"}, "expected_definition": revision,
            "inputs": {}, "parent": None}})

def output(runtime, receipt):
    return runtime.read({"kind": "execution_output", "execution": receipt["refs"]["execution"],
                         "port": "value"})

with tempfile.TemporaryDirectory() as directory:
    workspace = Path(directory) / "workspace"
    with open_workspace(workspace) as runtime:
        root = command(runtime, "composition.create", {"name": "Numeric report"})["refs"]["composition"]
        definitions = {
            "text": definition(runtime, root, importlib.import_module("plaina.text"), text_definition),
            "decode": definition(runtime, root, node_library,
                                 lambda code: node_library.node_definition(code, "decode_json")),
            "total": definition(runtime, root, json_numeric_total, json_numeric_total.total_definition),
            "multiply": definition(runtime, root, math_nodes,
                                   lambda code: math_nodes.math_definition(code, "multiply")),
        }
        edits = [{"kind": "add", "child": {"key": key, "definition": value,
            "settings": {"right": {"kind": "json", "value": 10}} if key == "multiply" else {},
            **({"initial_state": {"text": "[2,true]"}} if key == "text" else {})}}
            for key, value in definitions.items()]
        for source, target, port in (("text", "decode", "input"), ("decode", "total", "input"),
                                     ("total", "multiply", "left")):
            edits.append({"kind": "connect", "binding": {
                "source": {"child": source, "port": "value"},
                "target": {"child": target, "port": port}, "order": 0, "read": "current"}})
        nodes = command(runtime, "graph.edit", {"composition": root,
            "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": edits})["refs"]
        failed = submit(runtime, nodes["total"], definitions["total"]["revision"], "bad-total")
        assert failed["error"] is None  # Acceptance is separate from execution success.
        original_failure = runtime.inspect(failed["refs"]["execution"])["body"]
        assert original_failure["status"] == "failed" and original_failure["outputs"] is None
        assert original_failure["error"]["code"] == "invalid_command"
        command(runtime, "state.compare_set", {"instance": nodes["text"],
            "expected_revision": runtime.inspect(nodes["text"])["body"]["state_revision"],
            "value": {"text": "[2,3,-1]"}})
        assert runtime.evaluate({"node": nodes["multiply"], "port": "value"})["value"] == {
            "kind": "json", "value": 40}
        corrected = submit(runtime, nodes["total"], definitions["total"]["revision"], "corrected-total")
        assert output(runtime, corrected)["value"] == {"kind": "json", "value": 4}
    with open_workspace(workspace) as runtime:
        assert runtime.inspect(failed["refs"]["execution"])["body"] == original_failure
        assert output(runtime, failed)["error"]["code"] == "execution_unsuccessful"
        assert output(runtime, corrected)["value"] == {"kind": "json", "value": 4}
        assert submit(runtime, nodes["total"], definitions["total"]["revision"], "bad-total") == failed
```

For records, insert ordinary Projection between Decode JSON and Total and set
its `path` to `{"kind":"json","value":["amount"]}`. Text
`[{"amount":2},{"amount":3},{"amount":-1}]` projects `[2,3,-1]` and totals `4`.
Projection's generic JSON output binds directly to Total without specialization.

Saved outputs preserve consumed input observations and state/definition/code
revisions. Later edits affect previews and fresh commands. Replaying an accepted
command or reading saved output does not evaluate leaves; changing a command's
contents under the same ID is a conflict. Failure outputs remain absent after
correction and reopen. Malformed producer values can fail before Total admission;
inspect both the receipt and retained execution status.

From the checkout, run the isolated installed-candidate checks in PowerShell:

```powershell
$env:PYTHONPATH = 'src'
& C:/wt/.venvs/f6b544f6baafc7423dd9/Scripts/python.exe -B tests/test_json_numeric_total.py
```

The runner builds a wheel from copied checkout source, installs only into a
temporary target, compares installed source bytes, then executes
`python -m pytest tests/test_json_numeric_total.py -q -p no:cacheprovider` with
that target on `PYTHONPATH`. It leaves the shared dependency environment intact.
