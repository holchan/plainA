# Compare paired measurement series

Connect two editable Text nodes through separate Decode JSON nodes to Covariance's
`left` and `right` inputs. Connect its `value` to Math Greater Than's `left`, with
tagged number `0` as `right`. `[1,2]` with `[3,5]` gives float `0.5` and `true`;
changing the second Text to `[5,3]` gives `-0.5` and `false`. Pairing is positional.
Construction, placement, wiring, settings edits and preview retain no occurrence
and do not activate connected effectful consumers. Submit `run` explicitly to
retain the exact consumed values, state/definition revisions, code and topology.

`plaina.numeric_covariance` exports `population_covariance(left, right)`,
`covariance_definition(code)` and `execute_covariance(context, inputs)`. Each
operand must be a nonempty built-in list of at most 1024 finite built-in integers
or floats, excluding booleans. Lengths must match; no trailing values are dropped.
JSON-shaped references remain literal data and are never fetched.

Population covariance is `sum((x-mean(x))*(y-mean(y)))/n`. Integers and the exact
binary rational values of floats are accumulated exactly before the final
conversion. An integral result stays a built-in integer, including exact zero
and serializable integers larger than the maximum finite float. For other
results, Covariance checks the exact magnitude before rounding once to a float.
Ordinary signed underflow applies.
`[1,2,3]` with `[2,4,6]` gives `1.3333333333333333`; reversing the second series
gives `-1.3333333333333333`. A single pair or constant series gives integer `0`.
`[10**400,10**400+2]` with `[10**400,10**400+4]` gives integer `2` without
converting the inputs to floats. Exact integer outputs must also serialize.

The detached declaration is an ordinary pure retained Python leaf with
`effects=[]`, empty object state/defaults, required one-cardinality generic tagged
JSON value inputs, a one/null `run` action and the existing Math tagged-number
output. Decode JSON connects directly. The ABI consumes complete Observations,
for example `{"left":{"value":{"kind":"json","value":[1,2]},"sources":[]},"right":{"value":{"kind":"json","value":[3,5]},"sources":[]}}`,
and returns `{"value":{"kind":"json","value":0.5}}`.

The complete combined tagged request, complete ABI Observations (including all
provenance), and complete tagged result are detached with public serialization
`Limits(max_bytes=65536,max_depth=16,max_values=16384)`. Escaped envelope bytes
count. Validation includes both complete arrays and later malformed data before
semantic selection. Runtime's admission, observation and accumulated-evidence
budgets are unchanged. Trusted Python leaves are not a security sandbox.

## Publish, retain and correct

Run this example with an isolated installed wheel on `PYTHONPATH`. It captures
actual installed source through FileStore and pins source/artifact hashes before
`definition.put`. Its temporary workspace is closed and reopened before correction.

```python
import hashlib
import importlib
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from plaina.definitions import text_definition
from plaina import math_nodes, node_library, numeric_covariance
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
        root = accepted(runtime, "composition.create", {"name": "Paired measurements"})["composition"]
        definitions = {
            "text": publish(runtime, root, importlib.import_module("plaina.text"), text_definition),
            "decode": publish(runtime, root, node_library,
                lambda code: node_library.node_definition(code, "decode_json")),
            "covariance": publish(runtime, root, numeric_covariance,
                numeric_covariance.covariance_definition),
            "compare": publish(runtime, root, math_nodes,
                lambda code: math_nodes.math_definition(code, "greater_than")),
        }
        children = [
            {"key": name + "_text", "definition": definitions["text"], "settings": {},
             "initial_state": {"text": literal}}
            for name, literal in (("left", "[1,2]"), ("right", "[3,5]"))]
        children += [{"key": name + "_decode", "definition": definitions["decode"], "settings": {}}
                     for name in ("left", "right")]
        children += [{"key": "covariance", "definition": definitions["covariance"], "settings": {}},
                     {"key": "compare", "definition": definitions["compare"],
                      "settings": {"right": {"kind": "json", "value": 0}}}]
        edits = [{"kind": "add", "child": child} for child in children]
        for source, target, port in (("left_text", "left_decode", "input"),
                ("right_text", "right_decode", "input"), ("left_decode", "covariance", "left"),
                ("right_decode", "covariance", "right"), ("covariance", "compare", "left")):
            edits.append({"kind": "connect", "binding": {
                "source": {"child": source, "port": "value"},
                "target": {"child": target, "port": port}, "order": 0, "read": "current"}})
        nodes = accepted(runtime, "graph.edit", {"composition": root,
            "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": edits})

        def change_right(literal):
            accepted(runtime, "state.compare_set", {"instance": nodes["right_text"],
                "expected_revision": runtime.inspect(nodes["right_text"])["body"]["state_revision"],
                "value": {"text": literal}})

        def submit(identity):
            request = {"id": identity, "op": "execution.submit", "args": {
                "target": {"node": nodes["covariance"], "port": "run"}, "inputs": {}, "parent": None,
                "expected_definition": definitions["covariance"]["revision"]}}
            receipt = runtime.invoke(request)
            assert receipt["error"] is None, receipt
            return request, receipt

        def output(receipt):
            return runtime.read({"kind": "execution_output", "execution": receipt["refs"]["execution"],
                                 "port": "value"})

        assert runtime.evaluate({"node": nodes["compare"], "port": "value"})["value"]["value"] is True
        request, receipt = submit("original")
        original = output(receipt)
        assert original["value"] == {"kind": "json", "value": 0.5}
        change_right("[5,3]")
        _, revised = submit("revised")
        assert output(revised)["value"] == {"kind": "json", "value": -0.5}
        assert runtime.evaluate({"node": nodes["compare"], "port": "value"})["value"]["value"] is False
        change_right("[5,3,1]")
        failed_request, failed_receipt = submit("unequal")
        failed = runtime.inspect(failed_receipt["refs"]["execution"])["body"]
        assert failed["status"] == "failed" and failed["outputs"] is None
        assert failed["error"]["code"] == "invalid_selection"
    with open_workspace(directory) as runtime:
        assert runtime.invoke(request) == receipt and output(receipt) == original
        assert runtime.invoke(failed_request) == failed_receipt
        change_right("[3,5]")
        _, corrected = submit("corrected")
        assert output(corrected)["value"] == {"kind": "json", "value": 0.5}
        assert runtime.inspect(failed_receipt["refs"]["execution"])["body"] == failed
```

## Failure behavior

Empty or unequal lists and valid JSON nonnumeric members, including booleans,
return `invalid_selection`. Non-list inputs, unsupported types/subclasses, cycles
and nonfinite numbers return `invalid_command`. Invalid Unicode anywhere in the
request returns `invalid_utf8`; collection or serialization excess returns
`size_limit`. A nonintegral result beyond finite float range returns
`invalid_result` even if rounding would bring it back into range.
Errors contain only `Numeric covariance rejected: <code>`.
There is no partial result, coercion, truncation or reference resolution.

Missing required inputs and wrong tags are refused before admission and create no
occurrence. An admitted semantic failure retains failed status, both series and
their source revisions, and null outputs. For example, changing only the right
Text to `[5,3,1]` retains that new revision alongside the unchanged left revision.
Inspect status before using an accepted receipt. Correct the
Text or settings and submit a fresh command ID; the original failure and successes
remain readable after reopen. Identical-ID replay returns the original receipt
without evaluating leaves or repeating effects. Changed arguments under the same
ID return `command_conflict`. Reading saved outputs also evaluates no leaves.

Verify from the repository root using the configured dependency interpreter and
an isolated candidate wheel target on `PYTHONPATH`:
`python -m pytest tests/test_numeric_covariance.py -q -p no:cacheprovider`.
The focused suite checks installed/captured bytes, independent literal/rational/
Decimal oracles, publication hash refusals, a real consumer effect sentinel,
retained revisions/topology, failure correction and persistence across reopen.
