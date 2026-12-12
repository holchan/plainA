# Literal text padding

`plaina.text_padding.pad_text(text, width, fill, side)` prepares aligned literal
fields without truncating or changing the original Text. `side` is exactly
`"left"` (prepend fill) or `"right"` (append fill). Width is a built-in integer
from 0 through 1024, excluding booleans. Text and fill must be built-in strings
with valid Unicode scalars, and fill must contain exactly one code point.

`pad_text("7", 4, "0", "left")` returns `"0007"`;
`pad_text("?", 3, ".", "right")` returns `"?.."`;
`pad_text("e\u0301", 3, ".", "right")` returns `"e\u0301."`.
Width counts Unicode code points, including combining marks, rather than display
columns, grapheme clusters or UTF-8 bytes. Empty text may be padded. Text already
at or above width is preserved exactly. No normalization, trimming, coercion or
template expansion occurs, and invalid fill is refused even when unused.

`padding_definition(code, "left")` and `padding_definition(code, "right")`
return detached ordinary pure nodes with `effects=[]`, empty state and no
defaults. Required value inputs are `input` (Text), `width` (generic JSON) and
`fill` (Text). Output `value` is Text, and `run` is a null-schema action. These
schemas exactly match existing node-library Text and generic JSON schemas, so
Decode JSON can supply width without a narrowed declaration. `execute_left`
and `execute_right` consume Runtime observations. Runtime owns code publication,
source/definition/state revisions, input captures and retained outputs.

The helper checks the complete compact JSON request object with fields `input`,
`width`, `fill`, `side`. Retained entrypoints additionally validate and detach
the entire observation map, including unused source data, before transformation.
Both boundaries and the complete tagged output map use public serialization
`Limits(max_bytes=65536, max_depth=16, max_values=16384)`. JSON punctuation,
escaping, keys and provenance count toward these inclusive budgets. Runtime's
own budgets are unchanged. Unsupported types/subclasses, cycles, nonfinite
numbers, malformed observations and invalid arguments produce sanitized
`invalid_command`; malformed Unicode produces `invalid_utf8`; budget overflow
produces `size_limit`. No failure returns partial or truncated output.

## Executable composition and correction

Run the following Python example with this candidate installed as a wheel. It
publishes the installed source bytes through FileStore and Runtime commands,
then builds editable Text → Decode JSON → Left Padding → Join → Template.
Publication, editing, wiring and preview submit no occurrence or external work.
A deliberate `run` retains one result. A later invalid fill retains a failure
without outputs; correction uses a fresh command ID. Original evidence survives
edits, replay and reopen. Temporary workspace files are removed on exit.

```python
import hashlib
import importlib
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from plaina.definitions import text_definition
from plaina.node_library import node_definition
from plaina.runtime import open_workspace
from plaina.text_padding import padding_definition


def command(runtime, op, args, identity=None):
    receipt = runtime.invoke({"id": identity or uuid4().hex, "op": op, "args": args})
    assert receipt["error"] is None, receipt
    return receipt


def publish(runtime, owner, module):
    source = Path(importlib.import_module(module).__file__).resolve()
    file = command(runtime, "file.reference", {"owner": owner, "path": str(source)})["refs"]["file"]
    capture = command(runtime, "source.capture", {"file": file})["refs"]["capture"]
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None, "Install the wheel first"
    return {"source": capture, "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}


def output(runtime, receipt):
    return runtime.read({"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"})


with TemporaryDirectory() as directory:
    workspace = Path(directory) / "workspace"
    with open_workspace(workspace) as runtime:
        owner = command(runtime, "composition.create", {"name": "Literal report"})["refs"]["composition"]
        text = publish(runtime, owner, "plaina.text")
        library = publish(runtime, owner, "plaina.node_library")
        padding = publish(runtime, owner, "plaina.text_padding")
        bodies = {"text": text_definition(text), "decode": node_definition(library, "decode_json"),
                  "padding": padding_definition(padding, "left"), "join": text_definition(text, "join"),
                  "template": text_definition(text, "template")}
        definitions = {}
        for key, body in bodies.items():
            ref = command(runtime, "definition.put", {"body": body})["refs"]["definition"]
            definitions[key] = {"ref": ref, "revision": runtime.inspect(ref)["revision"]}

        def edit(edits):
            return command(runtime, "graph.edit", {"composition": owner,
                "expected_revision": runtime.inspect(owner)["body"]["graph_revision"], "edits": edits})

        edits = []
        for key, definition, settings, initial in [
            ("text", "text", {}, {"text": "7"}), ("width", "text", {}, {"text": "4"}),
            ("decode", "decode", {}, None),
            ("padding", "padding", {"fill": {"kind": "text", "value": "0"}}, None),
            ("join", "join", {"separator": ""}, None),
            ("template", "template", {"values": {"kind": "json", "value": {}}}, None)]:
            child = {"key": key, "definition": definitions[definition], "settings": settings}
            if initial is not None:
                child["initial_state"] = initial
            edits.append({"kind": "add", "child": child})
        refs = edit(edits)["refs"]
        connections = [("text", "padding", "input"), ("width", "decode", "input"),
                       ("decode", "padding", "width"), ("padding", "join", "parts"),
                       ("join", "template", "pattern")]
        edit([{"kind": "connect", "binding": {"source": {"child": source, "port": "value"},
              "target": {"child": target, "port": port}, "order": 0, "read": "current"}}
              for source, target, port in connections])
        assert runtime.evaluate({"node": refs["template"], "port": "value"})["value"] == {"kind": "text", "value": "0007"}

        def request(identity):
            return {"id": identity, "op": "execution.submit", "args": {
                "target": {"node": refs["padding"], "port": "run"}, "inputs": {}, "parent": None,
                "expected_definition": definitions["padding"]["revision"]}}

        first_request = request("original")
        first = runtime.invoke(first_request)
        assert first["error"] is None and output(runtime, first)["value"] == {"kind": "text", "value": "0007"}
        edit([{"kind": "settings", "child": "padding", "settings": {"fill": {"kind": "text", "value": "bad"}}}])
        failed_request = request("invalid-fill")
        failed = runtime.invoke(failed_request)
        failure = runtime.inspect(failed["refs"]["execution"])["body"]
        assert failure["status"] == "failed" and failure["outputs"] is None
        assert failure["error"]["code"] == "invalid_command"
        edit([{"kind": "settings", "child": "padding", "settings": {"fill": {"kind": "text", "value": "."}}}])
        corrected = runtime.invoke(request("corrected-fill"))
        assert output(runtime, corrected)["value"] == {"kind": "text", "value": "...7"}
    with open_workspace(workspace) as runtime:
        assert runtime.invoke(first_request) == first
        assert runtime.invoke(failed_request) == failed
        assert output(runtime, first)["value"] == {"kind": "text", "value": "0007"}
        assert runtime.inspect(failed["refs"]["execution"])["body"] == failure
        assert output(runtime, failed)["error"]["code"] == "execution_unsuccessful"
```

Padding is literal. If padded text containing `$` is wired into Template's
`pattern`, Template applies its existing syntax; use Join for literal concatenation
or supply the padded text as a Template substitution value when that distinction
matters. Padding does not alter the existing exact Text/Join/Template semantics.

## Focused installed verification

From the checkout in PowerShell, use a fresh target directory for each candidate:

```powershell
$python = 'C:/wt/.venvs/f6b544f6baafc7423dd9/Scripts/python.exe'
$scratch = Join-Path 'C:/tmp' ('plaina-padding-' + [guid]::NewGuid().ToString('N'))
& $python -m pip wheel --no-index --no-deps --no-build-isolation --wheel-dir "$scratch/wheels" .
& $python -m pip install --no-index --no-deps --target "$scratch/installed" "$scratch/wheels/plaina-0.1.0-py3-none-any.whl"
$env:PYTHONPATH = "$scratch/installed"
& $python -m pytest tests/test_text_padding.py -q
```

This installs only into the temporary target, never the shared dependency cache.
Tests compare installed and candidate source bytes, exercise both retained
entrypoints and source/artifact verification, and run the composition example
above. Tests exit nonzero on failure.
