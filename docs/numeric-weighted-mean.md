# Combine measurements with explicit weights

Wire two editable Text nodes through separate Decode JSON nodes to Weighted
Mean's `values` and `weights` inputs. Its numeric `value` output connects directly
to Math Greater Than's `left` input, with tagged number `20` supplied to `right`.
Text `[10,20,40]` and weights `[1,2,1]` produce float `22.5`; the comparison is
`true`. Construction, wiring, edits and preview create no occurrences or connected
sink effects. Explicitly submit `run` to retain inputs, source/state/definition
revisions, pinned Python source and the literal output.

`plaina.numeric_weighted_mean` exports `weighted_mean(values, weights)`,
`weighted_mean_definition(code)` and `execute_weighted_mean(context, inputs)`.
Both operands must be equal, nonempty built-in lists of at most 1024 finite
built-in integers or floats, excluding booleans. Weights must be nonnegative,
with at least one positive. Zero weights do not exempt measurements from
validation: `[10,99]` and `[1,0]` give float `10.0`, but a string in place of `99`
fails. JSON-shaped references remain literal data and are never fetched.

The calculation uses exact rational products, total and weight sum from the
supplied numbers, including the exact binary value of each float. It rounds only
the final quotient to a finite built-in float. `[1e308,1e308]` with weights
`[1e308,1e308]` yields `1e308` without intermediate overflow. Exact zero returns
positive `0.0`; ordinary float rounding applies to nonzero underflow.

The detached definition is an ordinary pure Python leaf with `effects=[]`, empty
object state and defaults, two required single generic tagged JSON inputs, a
single null `run` action and the existing Math tagged-number output schema.
For example, the ABI consumes
`{"values":{"value":{"kind":"json","value":[10,20,40]},"sources":[]},"weights":{"value":{"kind":"json","value":[1,2,1]},"sources":[]}}`
and returns `{"value":{"kind":"json","value":22.5}}`.

The complete combined tagged request, complete Observations at the ABI boundary,
and complete tagged result use public strict serialization with
`Limits(max_bytes=65536,max_depth=16,max_values=16384)`. Escaped envelope bytes
count. Validation precedes selection and includes later and unused data.
Containers are detached. Runtime's existing provenance and execution budgets are
unchanged: 1,048,576 retained bytes, depth 4, 8 descendants, 2 iterations and
30,000 ms. This is trusted Python, not a security sandbox.

## Publish, retain and recover

Run this example with the candidate wheel installed in an isolated target on
`PYTHONPATH`. It captures actual installed source through public File operations
and FileStore, pins the source and artifact digests, and uses public Runtime
commands. The temporary workspace belongs to the example.

```python
import hashlib
import importlib
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from plaina.definitions import text_definition
from plaina import math_nodes, node_library, numeric_weighted_mean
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


with TemporaryDirectory() as directory:
    with open_workspace(directory) as runtime:
        root = accepted(runtime, "composition.create", {"name": "Measurements"})["composition"]
        definitions = {
            "text": publish(runtime, root, importlib.import_module("plaina.text"), text_definition),
            "decode": publish(runtime, root, node_library,
                lambda code: node_library.node_definition(code, "decode_json")),
            "mean": publish(runtime, root, numeric_weighted_mean,
                numeric_weighted_mean.weighted_mean_definition),
            "compare": publish(runtime, root, math_nodes,
                lambda code: math_nodes.math_definition(code, "greater_than")),
        }
        children = [
            {"key": "measurements", "definition": definitions["text"], "settings": {},
             "initial_state": {"text": "[10,20,40]"}},
            {"key": "weights", "definition": definitions["text"], "settings": {},
             "initial_state": {"text": "[1,2,1]"}},
            *[{"key": key, "definition": definitions["decode"], "settings": {}}
              for key in ("decode_values", "decode_weights")],
            {"key": "mean", "definition": definitions["mean"], "settings": {}},
            {"key": "compare", "definition": definitions["compare"],
             "settings": {"right": {"kind": "json", "value": 20}}},
        ]
        edits = [{"kind": "add", "child": child} for child in children]
        for source, target, port in (("measurements", "decode_values", "input"),
                ("weights", "decode_weights", "input"), ("decode_values", "mean", "values"),
                ("decode_weights", "mean", "weights"), ("mean", "compare", "left")):
            edits.append({"kind": "connect", "binding": {
                "source": {"child": source, "port": "value"},
                "target": {"child": target, "port": port}, "order": 0, "read": "current"}})
        nodes = accepted(runtime, "graph.edit", {"composition": root,
            "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": edits})
        assert runtime.evaluate({"node": nodes["compare"], "port": "value"})["value"] == {
            "kind": "json", "value": True}
        request = {"id": "retain-weighted-mean", "op": "execution.submit", "args": {
            "target": {"node": nodes["mean"], "port": "run"}, "inputs": {}, "parent": None,
            "expected_definition": definitions["mean"]["revision"]}}
        receipt = runtime.invoke(request)
        output_request = {"kind": "execution_output", "execution": receipt["refs"]["execution"],
                          "port": "value"}
        original = runtime.read(output_request)
        assert original["value"] == {"kind": "json", "value": 22.5}

        def edit_weights(literal):
            accepted(runtime, "state.compare_set", {"instance": nodes["weights"],
                "expected_revision": runtime.inspect(nodes["weights"])["body"]["state_revision"],
                "value": {"text": literal}})

        edit_weights("[0,0,0]")
        failed_request = {**request, "id": "all-zero-weights"}
        failed_receipt = runtime.invoke(failed_request)
        assert failed_receipt["disposition"] == "accepted"
        failed = runtime.inspect(failed_receipt["refs"]["execution"])["body"]
        assert failed["status"] == "failed" and failed["outputs"] is None
        assert failed["error"]["code"] == "invalid_selection"
        edit_weights("[1,2,1]")
        fresh = runtime.invoke({**request, "id": "corrected-weights"})
        assert runtime.read({**output_request, "execution": fresh["refs"]["execution"]})["value"] == {
            "kind": "json", "value": 22.5}
    with open_workspace(directory) as runtime:
        assert runtime.invoke(request) == receipt
        assert runtime.invoke(failed_request) == failed_receipt
        assert runtime.read(output_request) == original
        assert runtime.inspect(failed_receipt["refs"]["execution"])["body"] == failed
```

Negative or all-zero weights, mismatched/empty arrays and unsuitable numeric
members use `invalid_selection`. More than 1024 members or a serialization budget
excess uses `size_limit`. Unsupported types, subclasses, cycles and nonfinite
numbers use `invalid_command`; invalid Unicode uses `invalid_utf8`. A final
quotient outside finite float range uses `invalid_result`. Errors contain fixed
payload-free messages `Weighted mean rejected: <code>`.

Semantic failures submitted directly to this leaf retain admitted failed
occurrences with exact inputs and null output. Correct the original Text producer
using `state.compare_set` and submit a fresh command ID; old results and failure
evidence stay unchanged. Missing required inputs, wrong tags and Runtime budget
excesses are refused before admission, creating no occurrence. Upstream decoder
failures may also prevent admission. Exact command replay and saved-output reads
after reopening do not evaluate producers or repeat connected effects.

Verify from the checkout with the configured interpreter:
`python -B -m pytest tests/test_numeric_weighted_mean.py -q -p no:cacheprovider`.
The test builds the exact candidate wheel in task-owned scratch, installs only
into its own target, and runs the behavioral checks and this example against
installed module bytes in a fresh process. The outer packaging test reports the
inner suite's output on failure; use `-s` to display its successful counts too.
Full installed-product qualification belongs to the integrator.
