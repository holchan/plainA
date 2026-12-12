# Count measurements in explicit bins

Connect two editable Text nodes through Decode JSON to Histogram's `values` and
`boundaries` inputs. Connect Histogram's `value` to Select with path
`["counts",2]`, then compare the selected number with `3` using Equal:

```text
Text("[-1,0,1,2,2,9]") -> Decode JSON -> Histogram.values
Text("[0,2]")         -> Decode JSON -> Histogram.boundaries
Histogram -> Select(path=["counts",2]) -> Equal(right=3)
```

Histogram returns `{"boundaries":[0,2],"counts":[1,2,3]}` and Equal returns
`true`. The first bin counts values below `0`; the second counts values at least
`0` and below `2`; the last counts values at least `2`. Cuts belong to the bin
on their right. No bins are inferred, and measurements are never reordered.

Runtime requires matching binding schemas. For this graph, publish the existing
Select implementation with its `value` output declared as the tagged number
schema used by the comparator's `left` input. Its generic `input` stays unchanged.
This editable declaration checks the selected result at the output boundary;
Select's retained implementation and Histogram's generic output stay unchanged.

## Python and node interfaces

`plaina.numeric_histogram` exports `histogram_values(values, boundaries)`,
`histogram_definition(code)` and `execute_histogram(context, inputs)`.
The direct function returns an object containing exactly `boundaries` and
`counts`. Both arguments must be built-in lists. Measurements contain 0..1024
finite built-in integers or floats; boundaries contain 0..1023 strictly
increasing finite built-in integers or floats. Booleans, numeric subclasses,
strings and nested values are rejected. Duplicate or descending cuts fail;
`-0.0` and `0` compare equal and cannot both be cuts.

The result has one more integer count than cuts, and counts sum to the number
of measurements. Empty measurements preserve every bin with zero counts. Empty
boundaries return `{"boundaries":[],"counts":[len(values)]}`. Comparisons never
convert integers to floats: adjacent integers such as `10**400` and `10**400+1`
remain distinct even alongside finite floats. Returned boundaries are detached
and retain integer/float types and floating zero signs.

The definition is an ordinary pure leaf with `effects=[]`, empty defaults and
empty object state. Required single value inputs `values` and `boundaries` and
output `value` use the existing generic tagged JSON schema. They accept Decode
JSON directly and allow Select on the result. A `run` action is single/null.
The factory detaches caller Code and ports, and accesses no external resource.

The ABI consumes two complete Observations, including their source records:

```json
{"values":{"value":{"kind":"json","value":[-1,0,1,2,2,9]},"sources":[]},
 "boundaries":{"value":{"kind":"json","value":[0,2]},"sources":[]}}
```

It returns
`{"value":{"kind":"json","value":{"boundaries":[0,2],"counts":[1,2,3]}}}`.
Runtime adds inherited provenance and the histogram definition revision.

## Publish and retain a result

Run this example with an installed candidate wheel on `PYTHONPATH`. It captures
the actual installed module bytes through FileStore and pins source digests and
the non-null installed artifact identity. The example owns its temporary workspace.

```python
import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from plaina import numeric_histogram
from plaina.runtime import open_workspace


def accepted(runtime, operation, args):
    receipt = runtime.invoke({"id": uuid4().hex, "op": operation, "args": args})
    assert receipt["error"] is None, receipt
    return receipt["refs"]


with TemporaryDirectory() as directory:
    with open_workspace(directory) as runtime:
        root = accepted(runtime, "composition.create", {"name": "Measurements"})["composition"]
        data = Path(numeric_histogram.__file__).read_bytes()
        file = accepted(runtime, "file.create", {"owner": root,
            "relative_path": "numeric_histogram.py", "content": data.decode("utf-8"),
            "encoding": "utf-8", "immutable": True})["file"]
        capture = accepted(runtime, "source.capture", {"file": file})["capture"]
        artifact = runtime.describe()["artifact_sha256"]
        assert artifact
        code = {"source": capture, "sha256": hashlib.sha256(data).hexdigest(),
                "artifact_sha256": artifact, "entrypoint": "unused"}
        ref = accepted(runtime, "definition.put", {
            "body": numeric_histogram.histogram_definition(code)})["definition"]
        definition = {"ref": ref, "revision": runtime.inspect(ref)["revision"]}
        node = accepted(runtime, "graph.edit", {"composition": root,
            "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": [
                {"kind": "add", "child": {"key": "histogram", "definition": definition,
                    "settings": {"values": {"kind": "json", "value": [-1,0,1,2,2,9]},
                                 "boundaries": {"kind": "json", "value": [0,2]}}}}]})["histogram"]
        request = {"id": "retain-histogram", "op": "execution.submit", "args": {
            "target": {"node": node, "port": "run"}, "inputs": {}, "parent": None,
            "expected_definition": definition["revision"]}}
        receipt = runtime.invoke(request)
        assert receipt["error"] is None
        assert runtime.inspect(receipt["refs"]["execution"])["body"]["status"] == "succeeded"
        output_request = {"kind": "execution_output", "execution": receipt["refs"]["execution"],
                          "port": "value"}
        original = runtime.read(output_request)
        assert original["value"] == {"kind": "json", "value": {
            "boundaries": [0,2], "counts": [1,2,3]}}
    with open_workspace(directory) as runtime:
        assert runtime.read(output_request) == original
        assert runtime.invoke(request) == receipt
```

Construction, placement, wiring, editing and repeated current previews create
no execution occurrences or downstream effects. Submit Histogram's `run`
deliberately to retain its exact consumed Observations, producer revisions,
definition revision and full output. Source edits affect a fresh command; the
original occurrence stays unchanged. Saved-output reads and replay of an
accepted command ID after close/reopen do not evaluate upstream nodes. Reusing
an ID for a different request is a command conflict.

## Limits and correction

The combined request and complete tagged output are validated and detached with
`Limits(max_bytes=65536,max_depth=16,max_values=16384)`. The ABI request includes
both Observations and their provenance. Results must fit including their tagged
output envelope; an oversized result never publishes partial counts. Python's
integer decimal conversion guard also remains enabled. Runtime limits are
unchanged: 1,048,576 retained bytes, 30,000 ms, depth 4, 8 descendants and
2 iterations. These are trusted Python leaves, not a sandbox.

Unsuitable JSON members or nonincreasing cuts fail with `invalid_selection`.
Collection count, byte, depth, value or integer conversion excess fails with
`size_limit`. Unsupported values, subclasses, cycles, nonfinite numbers and
malformed Observations fail with `invalid_command`; invalid Unicode fails with
`invalid_utf8`. Validation includes later members of either operand and source
records. Messages are fixed and payload-free: `Numeric histogram rejected: <code>`.

A well-tagged malformed list can be admitted, then retain a failed occurrence
with original inputs and null outputs. Correct the Text source and submit a
fresh command ID. The old failure and its observations remain readable after
reopen. Missing required ports or wrong-tag overrides are refused before
admission; failures resolving an upstream producer can prevent admission too.

From the checkout, verify using the configured dependency interpreter with an
isolated installed wheel target on `PYTHONPATH`:

```text
python -B -m pytest tests/test_numeric_histogram.py tests/test_numeric_median.py -q -p no:cacheprovider
```

The histogram tests check captured candidate bytes, the complete editable graph
above, exact numeric bins, request/output budget boundaries, retained provenance,
failed-run correction, real SQLite close/reopen and this runnable example.
