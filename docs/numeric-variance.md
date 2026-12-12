# Retain population variance

Compose ordinary pure nodes to compare measurement dispersion:

```text
Text("[2,4,4,4,5,5,7,9]") -> Decode JSON -> Variance -> Greater Than(right=3)
```

The population variance is integer `4` and the comparison is `true`. Editing Text
to `[7,7]` changes current variance to integer `0` and comparison to `false`.
Placement, wiring, editing and preview submit no executions. Deliberately submit
Variance's `run` action to retain a result, its exact consumed array, upstream
state/definition revisions and captured source/code/topology. Later edits do not
rewrite that evidence. Reading it or replaying its original command after reopen
calls no leaves and activates no downstream work.

## Numeric contract

`plaina.numeric_variance` exports `population_variance(values)`,
`variance_definition(code)` and `execute_variance(context, inputs)`.
The input must be a built-in list of 1..1024 finite built-in integers/floats;
booleans and subclasses are excluded. Validation detaches the whole request
before calculation; caller inputs remain untouched.

Population variance is the exact sum of squared deviations from the exact
arithmetic mean, divided by the population size N. Standard-library rational
arithmetic represents each float by its exact binary value. Large common offsets
neither overflow intermediate arithmetic nor erase small differences. This is
population variance; there is no sample correction, mean or median operation.

An exact result with denominator one returns a built-in integer, including zero.
Otherwise it converts once to float with nearest, ties-to-even rounding. Finite
underflow gives positive `0.0`; a nonintegral result outside finite float range
fails with `invalid_result`. For example:

| Input | Result |
| --- | --- |
| `[1,2]` | float `0.25` |
| `[7]` or `[1e308,1e308]` | integer `0` |
| `[10**400,10**400+2]` (Python values) | integer `1` |
| `[0,1,1]` | float `0.2222222222222222` |
| `[0,1e308,1]` | `invalid_result` |

The definition uses the existing generic tagged JSON `input` schema and math
numeric `value` schema. Both are single value ports. `run` is a single action
input with null schema. State and defaults are empty; behavior is `pure` with
`effects=[]`. An Observation such as
`{"input":{"value":{"kind":"json","value":[1,2]},"sources":[]}}`
returns `{"value":{"kind":"json","value":0.25}}`; Runtime attaches provenance.
The factory detaches its caller's Code record and performs no publication.

Complete combined inputs, complete Observations including sources, and complete
tagged results use public serialization with
`Limits(max_bytes=65536,max_depth=16,max_values=16384)`. Python's integer decimal
conversion guard also applies, including to very large integral results.
Runtime budgets stay unchanged: 1,048,576 cumulative retained bytes, 30,000 ms,
depth 4, 8 descendants and 2 iterations. These are trusted Python leaves, not a
code sandbox.

## Run a public installed composition

With a wheel installed in an isolated target on `PYTHONPATH`, save and run the
following script using the configured Python interpreter. It captures actual
installed module bytes through FileStore and public commands, pins the installed
artifact and source digests, and owns its temporary workspace.

```python
import hashlib
import importlib
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from plaina.definitions import text_definition
from plaina import math_nodes, node_library, numeric_variance
from plaina.runtime import open_workspace


def accepted(runtime, operation, args):
    receipt = runtime.invoke({"id": uuid4().hex, "op": operation, "args": args})
    assert receipt["error"] is None, receipt
    return receipt["refs"]


def publish(runtime, root, module, factory):
    data = Path(module.__file__).read_bytes()
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact, "Use an installed wheel"
    file = accepted(runtime, "file.create", {"owner": root,
        "relative_path": Path(module.__file__).name, "content": data.decode("utf-8"),
        "encoding": "utf-8", "immutable": True})["file"]
    capture = accepted(runtime, "source.capture", {"file": file})["capture"]
    code = {"source": capture,
            "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}
    ref = accepted(runtime, "definition.put", {"body": factory(code)})["definition"]
    return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}


with TemporaryDirectory() as directory:
    with open_workspace(directory) as runtime:
        root = accepted(runtime, "composition.create", {"name": "Measurements"})["composition"]
        definitions = {
            "text": publish(runtime, root, importlib.import_module("plaina.text"), text_definition),
            "decode": publish(runtime, root, node_library,
                lambda code: node_library.node_definition(code, "decode_json")),
            "variance": publish(runtime, root, numeric_variance, numeric_variance.variance_definition),
            "compare": publish(runtime, root, math_nodes,
                lambda code: math_nodes.math_definition(code, "greater_than")),
        }
        children = [{"key": key, "definition": definition, "settings": {}}
                    for key, definition in definitions.items()]
        children[0]["initial_state"] = {"text": "[2,4,4,4,5,5,7,9]"}
        children[-1]["settings"] = {"right": {"kind": "json", "value": 3}}
        edits = [{"kind": "add", "child": child} for child in children]
        for source, target, port in (("text", "decode", "input"),
                ("decode", "variance", "input"), ("variance", "compare", "left")):
            edits.append({"kind": "connect", "binding": {
                "source": {"child": source, "port": "value"},
                "target": {"child": target, "port": port}, "order": 0, "read": "current"}})
        nodes = accepted(runtime, "graph.edit", {"composition": root,
            "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": edits})
        assert runtime.evaluate({"node": nodes["compare"], "port": "value"})["value"] == {
            "kind": "json", "value": True}
        request = {"id": "retain-variance", "op": "execution.submit", "args": {
            "target": {"node": nodes["variance"], "port": "run"}, "inputs": {}, "parent": None,
            "expected_definition": definitions["variance"]["revision"]}}
        receipt = runtime.invoke(request)
        assert receipt["error"] is None
        output_request = {"kind": "execution_output", "execution": receipt["refs"]["execution"],
                          "port": "value"}
        original = runtime.read(output_request)
        assert original["value"] == {"kind": "json", "value": 4}
        accepted(runtime, "state.compare_set", {"instance": nodes["text"],
            "expected_revision": runtime.inspect(nodes["text"])["body"]["state_revision"],
            "value": {"text": "[7,7]"}})
        assert runtime.evaluate({"node": nodes["variance"], "port": "value"})["value"] == {
            "kind": "json", "value": 0}
        assert runtime.evaluate({"node": nodes["compare"], "port": "value"})["value"] == {
            "kind": "json", "value": False}
        fresh = runtime.invoke({**request, "id": "retain-fresh-variance"})
        assert fresh["error"] is None
    with open_workspace(directory) as runtime:
        assert runtime.invoke(request) == receipt
        assert runtime.read(output_request) == original
        assert runtime.read({**output_request, "execution": fresh["refs"]["execution"]})["value"] == {
            "kind": "json", "value": 0}
```

## Failure recovery

An empty array or valid JSON nonnumeric member, including a boolean, fails with
`invalid_selection`. Unsupported types, subclasses, cycles and nonfinite values
fail with `invalid_command`. Invalid Unicode anywhere in the request, including
provenance or later nested data, fails with `invalid_utf8`. Collection or
serialization limits fail with `size_limit`. Errors use fixed payload-free
messages `Numeric variance rejected: <code>`; no partial aggregate is returned.

For example, edit the Text to `[1,2,"bad"]` and submit Variance's `run` with a
new command ID. The receipt can be accepted while the retained execution has
status `failed`, exact consumed inputs and null outputs. Inspect execution status
before using a result. Correct Text to `[2,4,4,4,5,5,7,9]` and submit another new
ID to retain `4`. The failed occurrence remains unchanged across correction and
reopen. Replaying its old ID returns its original receipt without executing;
reusing an ID for different arguments returns `command_conflict`.

Missing required input or a wrong-tag override is refused before admission,
creating no occurrence. A failure resolving an upstream producer can likewise
prevent downstream admission. Explicitly running Variance does not run its
connected comparator or any effectful consumer.

Verify with `python -m pytest tests/test_numeric_variance.py -q`, using the
configured dependency interpreter and an isolated installed candidate wheel.
The tests compare installed/captured bytes to the candidate, check rational and
Decimal oracles, exercise real persistence/replay and execute this example.
