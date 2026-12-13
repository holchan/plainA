# Map measurements between explicit ranges

Use `plaina.numeric_interpolate.interpolate_value(value, input_start, input_end,
output_start, output_end, clamp)` to normalize supplied measurements. The five
numbers must be finite built-in integers or floats, excluding booleans and
subclasses; `clamp` must be a built-in bool. Nothing is sorted: descending input
and output ranges are valid.

The calculation converts each operand to an exact Fraction, computes
`t = (value - input_start) / (input_end - input_start)`, optionally clamps `t`
to `[0,1]`, and computes `output_start + t * (output_end - output_start)`.
Only the final nonintegral result rounds to a finite float. Integral results
remain integers even with float operands. Floats contribute their exact binary
values. For example:

```text
interpolate_value(25, 0, 100, 0, 1, True)   -> 0.25
interpolate_value(120, 0, 100, 0, 1, True)  -> 1 (integer)
interpolate_value(120, 0, 100, 0, 1, False) -> 1.2
interpolate_value(75, 100, 0, 0, 10, False) -> 2.5
interpolate_value(0, -1e308, 1e308, -1e308, 1e308, False) -> 0 (integer)
```

`interpolation_definition(code)` constructs a detached ordinary pure node with
empty object state, no defaults and `effects=[]`. It has five required Math number
inputs (`input`, `input_start`, `input_end`, `output_start`, `output_end`), a
required existing tagged boolean `clamp` input, a null `run` action and a Math
number `value` output. The measurement input is named `input` because Runtime
port IDs are unique across directions. `execute_interpolate(context, inputs)`
consumes complete Observations and returns, for example,
`{"value":{"kind":"json","value":0.25}}`. Construction and publication do
not transform values or execute connected work.

Wire Text through Decode JSON, Select and the `json_to_number` adapter to
`input`. Connect the mapped output to Math Greater Than's `left` and supply an
explicit threshold to `right`. Explicitly Run the comparison to retain the
decision; preview, editing, wiring and saved-output reads create no occurrences
or connected effects. Runtime retains the exact consumed inputs, state and
definition revisions, source bytes and host artifact identity.

## Publish, retain and recover

This example uses public commands to capture actual installed module bytes
through FileStore and publish ordinary definitions. Run it with an installed
candidate wheel on `PYTHONPATH`; the temporary workspace belongs to the example.

```python
import hashlib
import importlib
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from plaina.definitions import text_definition
from plaina import math_nodes, node_library, numeric_interpolate, value_adapters
from plaina.runtime import open_workspace


def accepted(runtime, operation, args):
    receipt = runtime.invoke({"id": uuid4().hex, "op": operation, "args": args})
    assert receipt["error"] is None, receipt
    return receipt["refs"]


def publish(runtime, root, module, factory):
    path = Path(module.__file__).resolve()
    data = path.read_bytes()
    file = accepted(runtime, "file.reference", {"owner": root, "path": str(path)})["file"]
    capture = accepted(runtime, "source.capture", {"file": file})["capture"]
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact, "Use an installed wheel"
    code = {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}
    ref = accepted(runtime, "definition.put", {"body": factory(code)})["definition"]
    return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}


def tagged(value):
    return {"kind": "json", "value": value}


with TemporaryDirectory() as directory:
    with open_workspace(directory) as runtime:
        root = accepted(runtime, "composition.create", {"name": "Normalize"})["composition"]
        definitions = {
            "text": publish(runtime, root, importlib.import_module("plaina.text"), text_definition),
            "decode": publish(runtime, root, node_library,
                lambda code: node_library.node_definition(code, "decode_json")),
            "select": publish(runtime, root, node_library,
                lambda code: node_library.node_definition(code, "select")),
            "number": publish(runtime, root, value_adapters,
                lambda code: value_adapters.adapter_definition(code, "json_to_number")),
            "map": publish(runtime, root, numeric_interpolate,
                numeric_interpolate.interpolation_definition),
            "compare": publish(runtime, root, math_nodes,
                lambda code: math_nodes.math_definition(code, "greater_than")),
        }
        children = [{"key": key, "definition": definition, "settings": {}}
                    for key, definition in definitions.items()]
        children[0]["initial_state"] = {"text": '{"measurement":25}'}
        children[2]["settings"] = {"path": tagged(["measurement"])}
        children[4]["settings"] = {"input_start": tagged(0), "input_end": tagged(100),
            "output_start": tagged(0), "output_end": tagged(1), "clamp": tagged(True)}
        children[5]["settings"] = {"right": tagged(0.2)}
        edits = [{"kind": "add", "child": child} for child in children]
        for source, target, port in (("text", "decode", "input"),
                ("decode", "select", "input"), ("select", "number", "input"),
                ("number", "map", "input"), ("map", "compare", "left")):
            edits.append({"kind": "connect", "binding": {
                "source": {"child": source, "port": "value"},
                "target": {"child": target, "port": port}, "order": 0, "read": "current"}})
        nodes = accepted(runtime, "graph.edit", {"composition": root,
            "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": edits})
        assert runtime.evaluate({"node": nodes["map"], "port": "value"})["value"] == tagged(0.25)
        request = {"id": "retain-decision", "op": "execution.submit", "args": {
            "target": {"node": nodes["compare"], "port": "run"}, "inputs": {}, "parent": None,
            "expected_definition": definitions["compare"]["revision"]}}
        receipt = runtime.invoke(request)
        assert receipt["error"] is None
        output_request = {"kind": "execution_output", "execution": receipt["refs"]["execution"],
                          "port": "value"}
        original = runtime.read(output_request)
        assert original["value"] == tagged(True)

        # Equal input endpoints fail even when clamped. Run the mapping leaf
        # directly to retain this semantic failure with null outputs.
        failed_request = {"id": "equal-endpoints", "op": "execution.submit", "args": {
            "target": {"node": nodes["map"], "port": "run"},
            "inputs": {"input_end": tagged(0)}, "parent": None,
            "expected_definition": definitions["map"]["revision"]}}
        failed_receipt = runtime.invoke(failed_request)
        assert failed_receipt["disposition"] == "accepted"
        failed = runtime.inspect(failed_receipt["refs"]["execution"])["body"]
        assert failed["status"] == "failed" and failed["outputs"] is None
        assert failed["error"]["code"] == "invalid_selection"

        accepted(runtime, "state.compare_set", {"instance": nodes["text"],
            "expected_revision": runtime.inspect(nodes["text"])["body"]["state_revision"],
            "value": {"text": '{"measurement":10}'}})
        corrected = runtime.invoke({**request, "id": "corrected-decision"})
        assert runtime.read({**output_request, "execution": corrected["refs"]["execution"]})["value"] == tagged(False)
    with open_workspace(directory) as runtime:
        assert runtime.invoke(request) == receipt
        assert runtime.invoke(failed_request) == failed_receipt
        assert runtime.read(output_request) == original
        assert runtime.inspect(failed_receipt["refs"]["execution"])["body"] == failed
```

Equal input endpoints use `invalid_selection`. A nonintegral final result outside
finite float range uses `invalid_result`. Integral outputs remain subject to codec
budgets. Unsupported types, subclasses, cycles and nonfinite numbers use
`invalid_command`; invalid Unicode uses `invalid_utf8`; serialization budget
excess uses `size_limit`. Every endpoint is validated even if clamping selects
the other endpoint. Errors contain fixed payload-free messages
`Interpolation rejected: <code>`.

The complete combined tagged direct request, every supplied Runtime Observation
including all Sources, and complete tagged output are validated and detached
using public `Limits(max_bytes=65536,max_depth=16,max_values=32768)`. Escaped
envelope bytes count. Runtime record and cumulative execution limits remain
unchanged: 1,048,576 retained bytes, depth 4, 8 descendants, 2 iterations and
30,000 ms. Exact integer codec limits also remain unchanged. This leaf performs
no external I/O and resolves no references embedded in supplied data.

For an admitted semantic failure, inspect its retained error, correct the
endpoints or producer, and submit a fresh command ID. Original inputs, null
outputs and failure evidence stay unchanged. Missing required inputs, wrong
tags and Runtime budget excesses are refused before admission. Upstream decoder
or typed adapter failures can also prevent admission. Replaying an original
command returns its receipt without reevaluation, including after SQLite reopen.

Verify with `python -m pytest tests/test_numeric_interpolate.py -q`. The focused
test builds the candidate wheel in task-owned scratch, installs into an isolated
target, and runs the behavior checks against installed module bytes in a fresh
interpreter. It checks that the Python block matches the tested function body
and calls that function directly. Add `-s` to display the inner test counts.
Full installed-product qualification belongs to the configured integrator.
