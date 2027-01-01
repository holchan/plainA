# Explicit Text wrapping

`plaina.text_wrap.wrap_text(text, width)` deliberately reflows supplied literal
Text. It uses Python's standard-library `textwrap` behavior with tabs left
unexpanded, whitespace characters replaced by spaces, sentence spacing unchanged,
long words broken as needed, hyphens kept inside their words, and boundary
whitespace dropped. Wrapped lines are joined by one LF. Empty and whitespace-only
input becomes empty Text, including mixtures of ASCII and Unicode whitespace
such as tabs, em spaces and line separators. The complete request, width and raw
Text are still validated before blank input is reflowed. This transformation
changes whitespace across the complete supplied paragraph; the original Text
node and the browser's visual line wrapping remain unchanged. A CRLF pair is
treated as one line break before
wrapping so it becomes one whitespace boundary rather than two adjacent spaces.

Width is a built-in JSON integer from 1 through 4096. Booleans, all floats
(including integral floats), integer subclasses and out-of-range values are
rejected. Width counts Unicode code points, not grapheme clusters, terminal
display columns or UTF-8 bytes. A combining mark and its base letter can wrap
separately, and wide glyphs still count as one code point.

```python
from plaina.text_wrap import wrap_text

assert wrap_text("alpha beta gamma", 10) == "alpha beta\ngamma"
assert wrap_text("abcdef", 2) == "ab\ncd\nef"
assert wrap_text("alpha\r\nbeta", 10) == "alpha beta"
```

`wrap_definition(code)` declares the ordinary pure Python leaf: required tagged
Text input `input`, required generic tagged JSON input `width`, a null-schema
`run` action, and tagged Text output `value`. It has no defaults or mutable state
and declares `effects=[]`. The implementation validates that the JSON payload is
an exact integer in range. Use an ordinary JSON-producing node for the width;
the generic JSON wire schema remains compatible with existing producers.

The helper checks the complete tagged request and raw Text with public
`Limits(max_bytes=65536, max_depth=16, max_values=16384)`. The retained entrypoint
validates and detaches all observations, including provenance and unused values,
before transforming. Runtime adds a capture of the consumed Text at admission.
The combined observations can therefore exceed the budget even when each fits
individually. The complete tagged Text output uses the same limits. JSON
escaping and newly inserted line feeds count toward the output budget, so an
output that grows past the limit fails completely with `size_limit`; it is never
truncated. Unsupported types, subclasses, cycles and non-finite numbers produce
payload-free `invalid_command` errors; malformed Unicode produces `invalid_utf8`.

## Compose and retain a wrapped report

This example requires an isolated installed wheel. It publishes each installed
module's actual bytes through FileStore and `definition.put`, connects editable
Text through Wrap and the existing Join and Template leaves, previews without
submitting, and retains explicit runs at two widths. Runtime retains the consumed
input observations, source and topology closure, code and output. The reopen
checks demonstrate that a later width edit does not rewrite the first result.

```python
import hashlib
import importlib
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from plaina.definitions import text_definition
from plaina.node_library import node_definition
from plaina.runtime import open_workspace
from plaina.text_wrap import wrap_definition


def command(runtime, operation, args, identity=None):
    receipt = runtime.invoke({"id": identity or uuid4().hex, "op": operation, "args": args})
    assert receipt["error"] is None, receipt
    return receipt["refs"]


def publish(runtime, owner, module_name):
    source = Path(importlib.import_module(module_name).__file__).resolve()
    file = command(runtime, "file.reference", {"owner": owner, "path": str(source)})["file"]
    capture = command(runtime, "source.capture", {"file": file})["capture"]
    return {"source": capture, "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
            "artifact_sha256": runtime.describe()["artifact_sha256"], "entrypoint": "unused"}


def edit(runtime, owner, changes):
    return command(runtime, "graph.edit", {"composition": owner,
        "expected_revision": runtime.inspect(owner)["body"]["graph_revision"], "edits": changes})


def put(runtime, body):
    ref = command(runtime, "definition.put", {"body": body})["definition"]
    return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}


def child(key, definition, settings=None, initial=None):
    item = {"key": key, "definition": definition, "settings": settings or {}}
    if initial is not None:
        item["initial_state"] = initial
    return {"kind": "add", "child": item}


def connect(source, target, port, order=0):
    return {"kind": "connect", "binding": {
        "source": {"child": source, "port": "value"},
        "target": {"child": target, "port": port}, "order": order, "read": "current"}}


def output(runtime, receipt):
    return runtime.read({"kind": "execution_output",
        "execution": receipt["execution"], "port": "value"})


with TemporaryDirectory() as directory:
    workspace = Path(directory) / "workspace"
    with open_workspace(workspace) as runtime:
        owner = command(runtime, "composition.create", {"name": "Wrapped report"})["composition"]
        text_code = publish(runtime, owner, "plaina.text")
        library_code = publish(runtime, owner, "plaina.node_library")
        wrap_code = publish(runtime, owner, "plaina.text_wrap")
        definitions = {
            "text": put(runtime, text_definition(text_code)),
            "decode": put(runtime, node_definition(library_code, "decode_json")),
            "wrap": put(runtime, wrap_definition(wrap_code)),
            "join": put(runtime, text_definition(text_code, "join")),
            "template": put(runtime, text_definition(text_code, "template")),
        }
        refs = edit(runtime, owner, [
            child("report", definitions["text"], initial={"text": "alpha beta gamma"}),
            child("width_text", definitions["text"], initial={"text": "10"}),
            child("decode", definitions["decode"]), child("wrap", definitions["wrap"]),
            child("suffix", definitions["text"], initial={"text": " tail"}),
            child("join", definitions["join"], {"separator": ""}),
            child("template", definitions["template"], {"values": {"kind": "json", "value": {}}}),
        ])
        edit(runtime, owner, [
            connect("report", "wrap", "input"),
            connect("width_text", "decode", "input"),
            connect("decode", "wrap", "width"),
            connect("wrap", "join", "parts"),
            connect("suffix", "join", "parts", 1),
            connect("join", "template", "pattern"),
        ])

        preview = runtime.evaluate({"node": refs["template"], "port": "value"})
        assert preview["value"] == {"kind": "text", "value": "alpha beta\ngamma tail"}

        def run(identity):
            return command(runtime, "execution.submit", {
                "target": {"node": refs["wrap"], "port": "run"}, "inputs": {}, "parent": None,
                "expected_definition": runtime.inspect(refs["wrap"])["body"]["definition"]["revision"]},
                identity)["execution"]

        first = run("first-width")
        first_output = output(runtime, {"execution": first})
        assert first_output["value"] == {"kind": "text", "value": "alpha beta\ngamma"}
        state = runtime.inspect(refs["width_text"])["body"]
        command(runtime, "state.compare_set", {"instance": refs["width_text"],
            "expected_revision": state["state_revision"], "value": {"text": "5"}})
        second = run("second-width")
        assert output(runtime, {"execution": second})["value"] == {
            "kind": "text", "value": "alpha\nbeta\ngamma"}

    with open_workspace(workspace) as runtime:
        assert output(runtime, {"execution": first})["value"] == {
            "kind": "text", "value": "alpha beta\ngamma"}
        assert output(runtime, {"execution": second})["value"] == {
            "kind": "text", "value": "alpha\nbeta\ngamma"}
```

The width input is generic JSON so an existing decoder or other compatible JSON
producer can be wired to it. The implementation—not the wire schema—rejects
booleans, floats and values outside 1..4096. Preview and editing do not submit a
run; only an explicit `run` captures and retains the current inputs. Replaying a
saved command returns its original receipt, and reading its output does not
reevaluate the node. To change formatting after a run, edit the width producer
and submit with a fresh command ID; the earlier output and consumed revisions
remain evidence of the earlier run.

## Focused installed verification

Build the candidate wheel and install it into a fresh target, keeping the shared
dependency environment unchanged. From the checkout in PowerShell:

```powershell
$python = (Resolve-Path '.venv/Scripts/python.exe').Path
$scratch = Join-Path 'C:/tmp' ('plaina-wrap-' + [guid]::NewGuid().ToString('N'))
& $python -m pip wheel --no-index --no-deps --no-build-isolation --wheel-dir "$scratch/wheels" .
& $python -m pip install --no-index --no-deps --target "$scratch/installed" "$scratch/wheels/plaina-0.1.0-py3-none-any.whl"
$env:PYTHONPATH = "$scratch/installed"
& $python -m pytest tests/test_text_wrap.py -q -p no:cacheprovider
```

The suite checks both Python blocks against the source of the examples it runs.
It compares installed module bytes to the candidate, then exercises the real
FileStore and SQLite-backed Runtime, saved-input revisions, input and output
budget failures, correction with a fresh submission, replay and reopen. The command must
run with the target on `PYTHONPATH`; importing the checkout source is not
installed-candidate evidence.
