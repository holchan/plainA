# Prepare a complete readable JSON report

Use `plaina.json_pretty.pretty_json(value, indent)` to format one supplied JSON
value as Text. For `{'b': [1, {'x': 'é'}], 'a': False}` with indent `2`, it returns:

```json
{
  "b": [
    1,
    {
      "x": "é"
    }
  ],
  "a": false
}
```

There is no trailing newline. Indent must be a built-in integer from 1 through 8;
booleans are rejected. Object insertion order, array order, integer precision,
floating signed zero, scalar types and Unicode scalars are preserved. Empty
containers remain `{}` and `[]`; null becomes `null`. Only JSON-required string
escapes are introduced. No sorting, normalization, coercion, reference resolution
or parsing is performed. Use Decode JSON first when the source is Text.

`pretty_definition(code)` declares an ordinary editable pure leaf with empty
state, empty defaults and `effects=[]`. Required single value inputs `input` and
`indent` use the existing generic tagged JSON schema. Output `value` uses the
existing exact tagged Text schema. The single `run` action accepts null.
`execute_pretty(context, inputs)` consumes two complete Runtime Observations,
`{"value":{"kind":"json","value":...},"sources":[...]}`, and returns
`{"value":{"kind":"text","value":<complete report>}}`. The host owns source
revisions, persistence and occurrences; the formatter has no I/O or mutable state.

The combined helper request `{"input":value,"indent":indent}`, complete leaf
input map (including provenance), and complete tagged Text result each obey public
`Limits(max_bytes=65536, max_depth=16, max_values=16384)`. Bytes include compact
JSON syntax and escaped report characters inside the Text envelope. Formatting
accumulates chunks only while that output budget permits them. Indentation or
escaping can exceed the output budget even when the compact input fits; the
operation fails with `size_limit` and never returns truncated JSON. Unsupported
values, subclasses, cycles and nonfinite numbers produce `invalid_command`;
surrogates, including object keys, produce `invalid_utf8`. Errors contain no
payload. Unknown or invalid later fields and provenance are checked before use.

The formatter preserves the order of its supplied resolved value. Runtime's
existing canonical record persistence can already have ordered object keys
before that value reaches the leaf; formatting does not recover source-document
key order. Public compact serialization, persistence and JSON Lines framing are
unchanged. This module is for readable reports, not a replacement wire codec.

## Retain an editable report

The following installed-wheel workflow publishes actual captured module bytes
with source and artifact pins, then builds:

```text
Text -> Decode JSON -> Pretty -> Text-to-JSON -> Object(key="body")
     -> JSON-to-string-map -> Template(values, pattern="Report:\n${body}")
```

The tag-only adapters and Object are independent ordinary nodes. They pass the
report as substitution data so literal dollar expressions inside JSON strings
remain literal. Sending arbitrary report text to Template's `pattern` instead
would deliberately interpret its dollar syntax.

Run this example with a candidate wheel installed on `PYTHONPATH`, then call
`prepare_report("reports-workspace")` with a new workspace path. It previews the
report, explicitly retains one occurrence, edits the source Text, retains a new
report, and verifies the original after reopening. Placement, wiring, previews,
edits, historical reads and exact command replay publish no work.

```python
import hashlib
import importlib
from pathlib import Path
from uuid import uuid4

from plaina.definitions import text_definition
from plaina.json_pretty import pretty_definition
from plaina.node_library import node_definition
from plaina.runtime import open_workspace
from plaina.value_adapters import adapter_definition


def prepare_report(workspace_path):
    def invoke(runtime, op, args, identity=None):
        receipt = runtime.invoke({"id": identity or uuid4().hex, "op": op, "args": args})
        assert receipt["error"] is None, receipt
        return receipt

    def publish(runtime, module_name, factory):
        data = Path(importlib.import_module("plaina." + module_name).__file__).read_bytes()
        artifact = runtime.describe()["artifact_sha256"]
        assert artifact is not None, "Use an installed candidate wheel"
        code = {"source": runtime.sources.retain(data), "sha256": hashlib.sha256(data).hexdigest(),
                "artifact_sha256": artifact, "entrypoint": "unused"}
        ref = invoke(runtime, "definition.put", {"body": factory(code)})["refs"]["definition"]
        return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}

    def json_value(value):
        return {"kind": "json", "value": value}

    def text_value(value):
        return {"kind": "text", "value": value}

    with open_workspace(workspace_path) as runtime:
        definitions = {
            "text": publish(runtime, "text", text_definition),
            "decode": publish(runtime, "node_library", lambda c: node_definition(c, "decode_json")),
            "pretty": publish(runtime, "json_pretty", pretty_definition),
            "bridge": publish(runtime, "value_adapters", lambda c: adapter_definition(c, "text_to_json")),
            "object": publish(runtime, "node_library", lambda c: node_definition(c, "object")),
            "map": publish(runtime, "value_adapters", lambda c: adapter_definition(c, "json_to_string_map")),
            "template": publish(runtime, "text", lambda c: text_definition(c, "template")),
        }
        root = invoke(runtime, "composition.create", {"name": "Readable report"})["refs"]["composition"]
        settings = {"pretty": {"indent": json_value(2)}, "object": {"key": text_value("body")},
                    "template": {"pattern": text_value("Report:\n${body}")}}
        edits = [{"kind": "add", "child": {"key": name, "definition": definition,
                  "settings": settings.get(name, {}), **({"initial_state": {"text":
                      '{"a":false,"b":[1,{"x":"é"}]}'}} if name == "text" else {})}}
                 for name, definition in definitions.items()]
        chain = [("text", "decode", "input"), ("decode", "pretty", "input"),
                 ("pretty", "bridge", "input"), ("bridge", "object", "input"),
                 ("object", "map", "input"), ("map", "template", "values")]
        edits += [{"kind": "connect", "binding": {"source": {"child": source, "port": "value"},
                   "target": {"child": target, "port": port}, "order": 0, "read": "current"}}
                  for source, target, port in chain]
        nodes = invoke(runtime, "graph.edit", {"composition": root,
            "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": edits})["refs"]
        preview = runtime.evaluate({"node": nodes["template"], "port": "value"})
        assert preview["value"]["value"].startswith('Report:\n{\n  "a": false,')
        request = {"target": {"node": nodes["template"], "port": "run"},
                   "expected_definition": definitions["template"]["revision"], "inputs": {}, "parent": None}
        first = invoke(runtime, "execution.submit", request, "original")
        output_request = {"kind": "execution_output", "execution": first["refs"]["execution"], "port": "value"}
        original = runtime.read(output_request)
        assert original["value"] == preview["value"]
        state_revision = runtime.inspect(nodes["text"])["body"]["state_revision"]
        assert {"kind": "state", "ref": nodes["text"], "revision": state_revision} in original["sources"]
        invoke(runtime, "state.compare_set", {"instance": nodes["text"], "expected_revision": state_revision,
            "value": {"text": '{"literal":"${next}","n":9007199254740993,"zero":-0.0}'}})
        current = runtime.evaluate({"node": nodes["template"], "port": "value"})
        assert current["value"] == text_value(
            'Report:\n{\n  "literal": "${next}",\n  "n": 9007199254740993,\n  "zero": -0.0\n}')
        second = invoke(runtime, "execution.submit", request, "fresh")
        new_request = {**output_request, "execution": second["refs"]["execution"]}
        assert runtime.read(new_request)["value"] == current["value"]
    with open_workspace(workspace_path) as runtime:
        assert runtime.read(output_request) == original
        assert runtime.read(new_request)["value"] == current["value"]
        assert invoke(runtime, "execution.submit", request, "original") == first
```

If formatting fails, inspect the retained execution: its status is `failed`,
`outputs` is null, and the exact consumed input observations remain available.
Reading that execution's output returns `execution_unsuccessful`. Correct the
Text or lower the indent, preview again, and submit with a fresh command ID. An
exact replay of the failed command returns the same failure evidence; it does
not format again. Larger reports need a deliberate smaller selection or another
output capability rather than silent truncation.

## Focused installed verification

From the checkout in PowerShell, use the configured dependency interpreter to
build a wheel and install it into a dedicated temporary target. Never install
the project into a shared dependency environment. Choose fresh paths below
`C:/tmp/` for each candidate; run from the assigned checkout:

```powershell
$python = '.venv/Scripts/python.exe'
& $python -m pip wheel --no-index --no-deps --no-build-isolation --wheel-dir C:/tmp/plaina-pretty-check/wheels .
& $python -m pip install --no-index --no-deps --target C:/tmp/plaina-pretty-check/installed C:/tmp/plaina-pretty-check/wheels/plaina-0.1.0-py3-none-any.whl
$env:PYTHONPATH = 'C:/tmp/plaina-pretty-check/installed'
& $python -m pytest tests/test_json_pretty.py -q
```

The tests compare installed module bytes with both the checkout and wheel,
verify the wheel hash against installation metadata and Runtime identity, and
exercise literal formatting, strict readback, byte/depth/value bounds, early
chunk refusal, persistent report revisions, failed expansion and fresh recovery.
The documented Python workflow is executed by the same test file. Missing
installed identity is a failed prerequisite. Configured integration qualification
owns the complete regression suite for the exact merged candidate.
