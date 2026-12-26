# Numeric report Text

`plaina.number_format.format_number(value, mode, precision)` renders a finite
built-in integer or float as Text. Supply exactly `fixed` or `scientific` and a
built-in integer precision from 0 through 18. Precision counts fractional digits
in the fixed value or scientific mantissa. There is no parsing, currency scaling,
locale lookup, grouping, caller format language or I/O. JSON encoding remains a
serialization operation; use Format when preparing a measurement for a report.
For exact scaled-decimal amounts, use [scaled decimal](scaled-decimal.md).

Floats use Python's standard `f`/`e` formatting, rounding the supplied binary float
with nearest-even ties. Thus `2.5` at zero fixed digits is `2`, `3.5` is `4`,
`1.25` at one digit is `1.2`, and `2.675` at two digits is `2.67`. Signed zero is
preserved: `-0.0` at two fixed digits is `-0.00`. Integers retain their original
precision: `10**30 + 1` becomes `1000000000000000000000000000001` at zero fixed
digits. Integer scientific formatting rounds the original integer once through
Decimal with a private nearest-even context. `1250` at two scientific digits is
`1.25e+03`. Scientific exponents have a sign and at least two digits.

Format checks both integer measurements and integer precision selectors against
a 4096-bit magnitude limit before decimal conversion. A larger operand returns
`size_limit`; a precision within that budget but outside 0..18 returns
`invalid_command`. Format bounds the full output before returning it.
Combined direct requests,
Runtime Observations (including every Source), and tagged output maps are
validated and detached with public serialization limits of 65536 bytes, depth 16
and 32768 value occurrences. Runtime's existing record and cumulative execution
budgets also apply. No result is truncated.

## Compose and retain a report

`format_definition(code)` constructs a detached ordinary pure definition with
required one-cardinality `input` (the existing Math number schema), `mode` and
`precision` (generic JSON), Text `value` output, one null `run` action, empty object
state/defaults and no effects. Construction does not read source or execute code.
Publish through Runtime with captured candidate source bytes and the installed
artifact identity. `execute_format(context, inputs)` implements the ordinary
Observation ABI; Runtime owns revisions, occurrences and retained evidence.

Compose Text `[2,3]` → Decode JSON → Mean → Format. Set Format's selectors to
JSON `"fixed"` and `2`. To connect its Text to Template's object-of-strings input,
use the existing Text-to-JSON adapter → Object (Text key `mean`) →
JSON-to-string-map adapter → Template, with pattern `Mean: ${mean}`. These adapters
change representation explicitly and do not parse the formatted result.

This example runs against an installed candidate. Preview creates no occurrence;
explicit Run on Template retains the complete report. Editing a producer affects
a fresh Run. Replay and saved-output reads preserve the original result after
SQLite close/reopen.

```python
from hashlib import sha256
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from plaina import node_library, numeric_mean, number_format, value_adapters
from plaina.definitions import text_definition
from plaina.runtime import open_workspace


def accepted(runtime, op, args):
    result = runtime.invoke({"id": uuid4().hex, "op": op, "args": args})
    assert result["error"] is None, result
    return result["refs"]


def publish(runtime, root, module, factory, name):
    data = Path(module.__file__).read_bytes()
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact, "Use an installed wheel"
    file = accepted(runtime, "file.create", {"owner": root,
        "relative_path": name + "-" + Path(module.__file__).name, "content": data.decode("utf-8"),
        "encoding": "utf-8", "immutable": True})["file"]
    capture = accepted(runtime, "source.capture", {"file": file})["capture"]
    code = {"source": capture, "sha256": sha256(data).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}
    ref = accepted(runtime, "definition.put", {"body": factory(code)})["definition"]
    return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}


with TemporaryDirectory() as directory:
    with open_workspace(directory) as runtime:
        root = accepted(runtime, "composition.create", {"name": "Measurement report"})["composition"]
        text = import_module("plaina.text")
        definitions = {}
        for key, module, factory in [
            ("text", text, text_definition),
            ("decode", node_library, lambda code: node_library.node_definition(code, "decode_json")),
            ("mean", numeric_mean, numeric_mean.mean_definition),
            ("format", number_format, number_format.format_definition),
            ("bridge", value_adapters, lambda code: value_adapters.adapter_definition(code, "text_to_json")),
            ("object", node_library, lambda code: node_library.node_definition(code, "object")),
            ("map", value_adapters, lambda code: value_adapters.adapter_definition(code, "json_to_string_map")),
            ("template", text, lambda code: text_definition(code, "template")),
        ]:
            definitions[key] = publish(runtime, root, module, factory, key)
        settings = {
            "format": {"mode": {"kind": "json", "value": "fixed"},
                       "precision": {"kind": "json", "value": 2}},
            "object": {"key": {"kind": "text", "value": "mean"}},
            "template": {"pattern": {"kind": "text", "value": "Mean: ${mean}"}},
        }
        edits = []
        for key, definition in definitions.items():
            child = {"key": key, "definition": definition, "settings": settings.get(key, {})}
            if key == "text":
                child["initial_state"] = {"text": "[2,3]"}
            edits.append({"kind": "add", "child": child})
        for source, target, port in [("text", "decode", "input"), ("decode", "mean", "input"),
                ("mean", "format", "input"), ("format", "bridge", "input"),
                ("bridge", "object", "input"), ("object", "map", "input"),
                ("map", "template", "values")]:
            edits.append({"kind": "connect", "binding": {
                "source": {"child": source, "port": "value"},
                "target": {"child": target, "port": port}, "order": 0, "read": "current"}})
        nodes = accepted(runtime, "graph.edit", {"composition": root,
            "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": edits})
        assert runtime.evaluate({"node": nodes["template"], "port": "value"})["value"] == {
            "kind": "text", "value": "Mean: 2.50"}
        request = {"id": "retain-report", "op": "execution.submit", "args": {
            "target": {"node": nodes["template"], "port": "run"}, "inputs": {}, "parent": None,
            "expected_definition": definitions["template"]["revision"]}}
        receipt = runtime.invoke(request)
        assert receipt["error"] is None
        output = {"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"}
        original = runtime.read(output)
        assert original["value"] == {"kind": "text", "value": "Mean: 2.50"}
        accepted(runtime, "state.compare_set", {"instance": nodes["text"],
            "expected_revision": runtime.inspect(nodes["text"])["body"]["state_revision"],
            "value": {"text": "[3,4]"}})
        fresh = runtime.invoke({**request, "id": "retain-corrected-report"})
        assert fresh["error"] is None
    with open_workspace(directory) as runtime:
        assert runtime.invoke(request) == receipt
        assert runtime.read(output) == original
        assert runtime.read({**output, "execution": fresh["refs"]["execution"]})["value"] == {
            "kind": "text", "value": "Mean: 3.50"}
```

## Failure and recovery

Invalid modes, precision, types, booleans, subclasses, nonfinite values, cycles
and unsupported values fail with sanitized `invalid_command`. Invalid Unicode
fails with `invalid_utf8`, including in unused data or provenance. Excess integer
or serialization budgets fail with `size_limit`. Messages are always
`Number format rejected: <code>` without payloads.

A valid JSON-tagged but unsupported mode submitted directly to Format is admitted
as a failed occurrence with exact consumed inputs and null outputs. Change the
mode to `fixed`, supply precision `2`, and Run with a fresh command ID. The old
failure remains unchanged; replay returns its receipt without reevaluation.
A missing required input or wrong-tag override is refused before admission and
creates no occurrence. A failing upstream producer can prevent downstream
admission. Runtime refuses source-digest or installed-artifact mismatches at
publication; capture matching candidate bytes and use the current host artifact.

Verify from the checkout with `python -m pytest tests/test_number_format.py -q`,
using the configured dependency interpreter and an isolated installed wheel target
on `PYTHONPATH`. The focused suite checks that this example matches the Python
function it runs and compares installed and captured module bytes with the
candidate source.
