# Retain a numeric mean

Connect editable Text through Decode JSON to Mean, then connect Mean's
numeric output to the existing Greater Than node's `left` input. Supply a tagged
number such as `4` to `right`:

```text
Text("[2,4,9]") -> Decode JSON -> Mean -> Greater Than(right=4)
```

The mean is integer `5` and the comparison is `true`. Editing Text to
`[1,2]` gives float `1.5` and `false`. Construction, wiring, editing and
preview create no execution occurrences. Submit Mean's `run` action deliberately
to retain its mean, resolved array, upstream state and definition revisions.
Later edits affect fresh commands; earlier occurrences remain unchanged after
closing and reopening the workspace. Replaying an accepted command ID returns
its original receipt without evaluating again.

## Values and limits

`plaina.numeric_mean` exports `mean_value(values)`, `mean_definition(code)`
and the Runtime ABI entrypoint `execute_mean(context, inputs)`.

`values` must be a built-in list of 1..1024 finite built-in integers or floats.
Booleans, subclasses, nested collections and coercible strings are not numbers.
The complete request is validated and detached before numeric selection.
Standard-library rational arithmetic accumulates every integer and the exact binary
value of every float, then divides by the count before any rounding. This avoids
ordered-sum overflow and cancellation loss without changing the existing Sum leaf.

All-integer inputs return an exact integer when the mean is integral, including
`[10**400,10**400+2]` returning `10**400+1`. Otherwise the exact rational mean
rounds once to a finite float. Mixed/float inputs always return a float. Examples:
`[1,2]` returns `1.5`, `[1e308,1e308]` returns `1e308`,
`[1e16,1,-1e16]` returns `0.3333333333333333`, and
`[5e-324,5e-324]` returns `5e-324`. Exact floating zero returns positive zero.
A nonintegral mean beyond floating range, such as `[10**400,10**400+1]`,
fails with `invalid_result`; it never returns infinity or partial output.

The definition has empty object state, empty defaults, pure behavior and
`effects=[]`. `run` is a one/null input action. Required single value input
`input` uses the existing generic tagged JSON schema, allowing direct Decode JSON
wiring. Output `value` uses the existing math tagged number schema, allowing
direct comparator wiring. It consumes an Observation such as
`{"input":{"value":{"kind":"json","value":[2,4,9]},"sources":[]}}` and returns
`{"value":{"kind":"json","value":5}}`. Runtime attaches inherited provenance
and the mean definition revision. The factory detaches caller Code and
declarations and performs no publication or evaluation.

The leaf validates complete requests, including Observation sources and later
members, and complete tagged results through public serialization with
`Limits(max_bytes=65536,max_depth=16,max_values=16384)`. Integer decimal conversion
also retains Python's guard. Runtime's existing execution limits remain in force:
1,048,576 cumulative retained bytes, 30,000 ms, depth 4, 8 descendants and
2 iterations. These are trusted Python leaves, not a code sandbox.

## Publish and run an installed graph

Use an installed candidate wheel on `PYTHONPATH`. This example captures actual
installed module bytes through FileStore, pins their source digest and installed
artifact hash, and publishes ordinary definitions through public Runtime commands.
The temporary workspace belongs to the example.

```python
import hashlib
import importlib
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from plaina.definitions import text_definition
from plaina import math_nodes, node_library, numeric_mean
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
            "mean": publish(runtime, numeric_mean, numeric_mean.mean_definition),
            "compare": publish(runtime, math_nodes,
                lambda code: math_nodes.math_definition(code, "greater_than")),
        }
        root = accepted(runtime, "composition.create", {"name": "Measurements"})["composition"]
        children = [{"key": key, "definition": definition, "settings": {}}
                    for key, definition in definitions.items()]
        children[0]["initial_state"] = {"text": "[2,4,9]"}
        children[-1]["settings"] = {"right": {"kind": "json", "value": 4}}
        edits = [{"kind": "add", "child": child} for child in children]
        for source, target, port in (("text", "decode", "input"),
                ("decode", "mean", "input"), ("mean", "compare", "left")):
            edits.append({"kind": "connect", "binding": {
                "source": {"child": source, "port": "value"},
                "target": {"child": target, "port": port}, "order": 0, "read": "current"}})
        nodes = accepted(runtime, "graph.edit", {"composition": root,
            "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": edits})
        assert runtime.evaluate({"node": nodes["compare"], "port": "value"})["value"] == {
            "kind": "json", "value": True}
        request = {"id": "retain-mean", "op": "execution.submit", "args": {
            "target": {"node": nodes["mean"], "port": "run"}, "inputs": {}, "parent": None,
            "expected_definition": definitions["mean"]["revision"]}}
        receipt = runtime.invoke(request)
        assert receipt["error"] is None
        output_request = {"kind": "execution_output", "execution": receipt["refs"]["execution"],
                          "port": "value"}
        original = runtime.read(output_request)
        assert original["value"] == {"kind": "json", "value": 5}
        accepted(runtime, "state.compare_set", {"instance": nodes["text"],
            "expected_revision": runtime.inspect(nodes["text"])["body"]["state_revision"],
            "value": {"text": "[1,2]"}})
        assert runtime.evaluate({"node": nodes["mean"], "port": "value"})["value"] == {
            "kind": "json", "value": 1.5}
        fresh = runtime.invoke({**request, "id": "retain-fresh-mean"})
        assert fresh["error"] is None
    with open_workspace(directory) as runtime:
        assert runtime.invoke(request) == receipt
        assert runtime.read(output_request) == original
        assert runtime.read({**output_request, "execution": fresh["refs"]["execution"]})["value"] == {
            "kind": "json", "value": 1.5}
```

## Failure and correction

A well-tagged empty array or later unsuitable member such as
`[1,2,"private-payload"]` fails with `invalid_selection`. More than 1024 members
or a serialization budget excess fails with `size_limit`. Unsupported types,
subclasses, cycles and nonfinite values fail with `invalid_command`; invalid
Unicode fails with `invalid_utf8`, even in later data or provenance. Errors use
fixed payload-free messages `Numeric mean rejected: <code>`.

Submitting a well-tagged semantic failure directly to Mean retains a failed
occurrence with exact inputs and no output. Edit the upstream Text to `[2,4,9]`
and submit a fresh command ID to retain integer `5` and observe comparison `true`.
The old failed evidence remains readable after reopen; replaying its command
returns its old receipt. A missing required input or wrong-tag command override
is refused before admission and creates no occurrence. A failure resolving an
upstream producer can also prevent admission to a downstream target.

Verify with `python -m pytest tests/test_numeric_mean.py -q`, using the configured
dependency interpreter and a wheel installed only into an isolated target on
`PYTHONPATH`. The tests compare captured and installed module bytes to the candidate,
exercise real persistence and replay, and execute the example above.
