# Compare numeric component magnitudes

Compose ordinary pure nodes to compare a supplied vector's magnitude:

```text
Text("[3,4]") -> Decode JSON -> Norm -> Greater Than(right=4)
```

The magnitude is float `5.0` and the comparison is `true`. Editing Text to
`[0,0]` changes current magnitude to positive `0.0` and comparison to `false`.
Construction, publication, wiring, edits and pure preview create no occurrences
or external effects. Submit Norm's `run` action explicitly to retain its result,
exact consumed inputs, state/definition revisions and captured code/topology.
Replaying the identical command or reading saved output after reopen does no
new evaluation. A fresh command consumes the updated inputs without rewriting
original evidence.

## Numeric and node contracts

`plaina.numeric_norm` exports `norm_value(values)`, `norm_definition(code)` and
`execute_norm(context, inputs)`. Supply a built-in list of at most 1024 finite
built-in integers/floats. Booleans, subclasses and coercion are excluded. Empty
is a valid zero-dimensional vector. Complete validation precedes arithmetic;
caller values and order remain unchanged.

The result is always a built-in nonnegative finite float. Standard-library
`math.hypot` scales its arithmetic to avoid overflow/underflow of intermediate
squares. This computes Euclidean magnitude, with ordinary float rounding:

| Components | Result |
| --- | --- |
| `[3,4]` | `5.0` |
| `[-3,4,12]` | `13.0` |
| `[]` or `[-0.0,0]` | positive `0.0` |
| `[1e308,1e308]` | approximately `1.4142135623730951e308` |
| `[1e-300,1e-300]` | approximately `1.414213562373095e-300` |
| `[5e-324,0]` | `5e-324` |
| `[1e308,1e308,1e308,1e308]` or Python `[10**400]` | `invalid_result` |

The detached pure Python definition reuses the existing generic tagged JSON
`input` schema and exact math tagged number `value` schema. Each is a single
value port; `run` is a single action input with null schema. Defaults and object
state are empty; `effects=[]`. An Observation
`{"input":{"value":{"kind":"json","value":[3,4]},"sources":[]}}`
returns `{"value":{"kind":"json","value":5.0}}`; Runtime attaches provenance.
The factory validates and detaches the supplied Code record and publishes nothing.

The complete combined tagged request, direct Observations including all sources,
and complete output map use public serialization
`Limits(max_bytes=65536,max_depth=16,max_values=16384)`. Python's integer decimal
conversion guard also applies. Runtime budgets remain 1,048,576 retained bytes,
30,000 ms, depth 4, 8 descendants and 2 iterations. Trusted Python execution is
not a security sandbox.

## Run an installed composition

Install a candidate wheel into an isolated target on `PYTHONPATH`, then run this
script with the configured Python interpreter. It uses a temporary workspace,
real FileStore captures of installed module bytes and `definition.put` with
source SHA256 and installed artifact identity. Publication validates both pins.

```python
import hashlib
import importlib
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from plaina.definitions import text_definition
from plaina import math_nodes, node_library, numeric_norm
from plaina.runtime import open_workspace


def accepted(runtime, operation, args):
    receipt = runtime.invoke({"id": uuid4().hex, "op": operation, "args": args})
    assert receipt["error"] is None, receipt
    return receipt["refs"]


def publish(runtime, module, factory):
    data = Path(module.__file__).read_bytes()
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact, "Use an installed wheel"
    code = {"source": runtime.sources.retain(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}
    ref = accepted(runtime, "definition.put", {"body": factory(code)})["definition"]
    return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}


with TemporaryDirectory() as directory:
    with open_workspace(directory) as runtime:
        definitions = {
            "text": publish(runtime, importlib.import_module("plaina.text"), text_definition),
            "decode": publish(runtime, node_library,
                lambda code: node_library.node_definition(code, "decode_json")),
            "norm": publish(runtime, numeric_norm, numeric_norm.norm_definition),
            "compare": publish(runtime, math_nodes,
                lambda code: math_nodes.math_definition(code, "greater_than")),
        }
        root = accepted(runtime, "composition.create", {"name": "Measurements"})["composition"]
        children = [{"key": key, "definition": definition, "settings": {}}
                    for key, definition in definitions.items()]
        children[0]["initial_state"] = {"text": "[3,4]"}
        children[-1]["settings"] = {"right": {"kind": "json", "value": 4}}
        edits = [{"kind": "add", "child": child} for child in children]
        for source, target, port in (("text", "decode", "input"),
                ("decode", "norm", "input"), ("norm", "compare", "left")):
            edits.append({"kind": "connect", "binding": {
                "source": {"child": source, "port": "value"},
                "target": {"child": target, "port": port}, "order": 0, "read": "current"}})
        nodes = accepted(runtime, "graph.edit", {"composition": root,
            "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": edits})
        assert runtime.evaluate({"node": nodes["compare"], "port": "value"})["value"] == {
            "kind": "json", "value": True}
        request = {"id": "retain-norm", "op": "execution.submit", "args": {
            "target": {"node": nodes["norm"], "port": "run"}, "inputs": {}, "parent": None,
            "expected_definition": definitions["norm"]["revision"]}}
        receipt = runtime.invoke(request)
        assert receipt["error"] is None
        output_request = {"kind": "execution_output", "execution": receipt["refs"]["execution"],
                          "port": "value"}
        original = runtime.read(output_request)
        assert original["value"] == {"kind": "json", "value": 5.0}
        accepted(runtime, "state.compare_set", {"instance": nodes["text"],
            "expected_revision": runtime.inspect(nodes["text"])["body"]["state_revision"],
            "value": {"text": "[0,0]"}})
        assert runtime.evaluate({"node": nodes["norm"], "port": "value"})["value"] == {
            "kind": "json", "value": 0.0}
        fresh = runtime.invoke({**request, "id": "retain-fresh-norm"})
        assert fresh["error"] is None
    with open_workspace(directory) as runtime:
        assert runtime.invoke(request) == receipt
        assert runtime.read(output_request) == original
        assert runtime.read({**output_request, "execution": fresh["refs"]["execution"]})["value"] == {
            "kind": "json", "value": 0.0}
```

## Failure and correction

Unsuitable JSON component types, such as `[3,4,true]` or `[3,"private-payload"]`,
fail with `invalid_selection`. Malformed list/tag/Observation/Code envelopes,
unsupported Python values, subclasses, cycles and nonfinite inputs fail with
`invalid_command`. Invalid Unicode anywhere in a request or source uses
`invalid_utf8`. Count, byte, depth, value-count or integer conversion excess uses
`size_limit`. A magnitude outside finite float range uses `invalid_result`;
no infinity or partial result is returned. Messages are payload-free:
`Numeric norm rejected: <code>`.

Set Text to `[1e308,1e308,1e308,1e308]` and submit Norm's `run` action.
Runtime accepts the command and retains the failed occurrence with the original
components, null outputs and `invalid_result`. Change Text to `[3,4]` and submit
Norm again with a fresh command ID to retain `5.0`.
The original failure stays unchanged after reopen; replay returns its original
receipt. Missing inputs, wrong tags and Runtime budget excess may be rejected
before admission and create no occurrence.

From the checkout, run
`python -m pytest tests/test_numeric_norm.py -q -p no:cacheprovider` with the
configured dependency interpreter and isolated installed wheel target on
`PYTHONPATH`. The tests compare installed and captured candidate bytes, use
independent high-precision Decimal oracles and exercise retention, replay and reopen.
They check that the script above matches the test function body exactly and run
that function directly. This focused check does not replace merged-candidate
installed-package qualification.
