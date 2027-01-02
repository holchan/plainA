# Expand literal report tabs

`plaina.text_expandtabs.expand_tabs(text, width)` replaces actual tab characters
with spaces through the next multiple of `width`. Width is a built-in integer
from 1 through 256; booleans and floats are refused. CR and LF each reset the
column to zero and remain unchanged, including CRLF pairs. Every other Unicode
code point advances one column, including NUL, combining marks, emoji and U+2028.
This is code-point alignment, without terminal display-width inference or Unicode
normalization. For example, `expand_tabs("a\tb\r\n\tX\rc\td\n", 4)` returns
`"a   b\r\n    X\rc   d\n"` with actual preserved terminators.

`tabs_definition(code)` returns a detached ordinary pure Python leaf using the
retained Code record supplied by the caller. Required one-cardinality value
inputs are `input` (public Text schema) and `width` (public Math tagged-number
schema). Output `value` is Text. The sole action is null-valued `run`; defaults
and object state are empty, and `effects=[]`. `execute_expand` consumes resolved
Runtime observations. It does not register providers, resolve reference-shaped
JSON, or change Runtime's provenance budgets.

The combined tagged `input` and `width` request and the resulting tagged Text
Value each use `Limits(max_bytes=65536, max_depth=16, max_values=16384)`.
Keys, punctuation and JSON escapes count. A result of exactly 65,536 bytes
including `{"kind":"text","value":...}` fits. The outer `value` port map is
separate. Runtime observations, including all source data, are validated under
Runtime's own limits. A capture added on Run leaves the operand budget intact.
Expand Tabs checks the exact raw UTF-8 and escaped tagged result sizes before
allocating spaces. No truncation or partial output is returned.
Unsupported values/subclasses, cycles and nonfinite
numbers produce payload-free `invalid_command`; invalid Unicode produces
`invalid_utf8`; exceeded budgets or width above 256 produce `size_limit`.
Nonpositive integer widths produce `invalid_selection`, even for empty Text.

## Public composition and failure recovery

Run this example with the candidate wheel installed. It publishes the actual
installed module bytes through FileStore's public commands, places editable
Text → Expand Tabs → Join (`separator="|"`) and another Text containing `end`.
A Math Add node provides a wired numeric width. Its initial zero width passes
admission but retains a failed occurrence with null outputs. Correcting its
supplied operand and using a fresh command retains the expanded report. A later
Text state edit affects only a fresh occurrence. Preview, placement, edits and
wiring submit no execution. The tests also exercise a state-owned numeric
producer and a real connected effect sentinel.

```python
import hashlib
import importlib
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from plaina.definitions import text_definition
from plaina.math_nodes import math_definition
from plaina.runtime import open_workspace
from plaina.text_expandtabs import tabs_definition


def command(runtime, op, args):
    receipt = runtime.invoke({"id": uuid4().hex, "op": op, "args": args})
    assert receipt["error"] is None, receipt
    return receipt


def publish(runtime, owner, module):
    source = Path(importlib.import_module("plaina." + module).__file__).resolve()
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
        owner = command(runtime, "composition.create", {"name": "Report"})["refs"]["composition"]
        text = publish(runtime, owner, "text")
        bodies = {"text": text_definition(text), "join": text_definition(text, "join"),
            "expand": tabs_definition(publish(runtime, owner, "text_expandtabs")),
            "width": math_definition(publish(runtime, owner, "math_nodes"), "add")}
        definitions = {}
        for key, body in bodies.items():
            ref = command(runtime, "definition.put", {"body": body})["refs"]["definition"]
            definitions[key] = {"ref": ref, "revision": runtime.inspect(ref)["revision"]}

        def edit(edits):
            return command(runtime, "graph.edit", {"composition": owner,
                "expected_revision": runtime.inspect(owner)["body"]["graph_revision"], "edits": edits})

        zero = {"left": {"kind": "json", "value": 0}, "right": {"kind": "json", "value": 0}}
        edits = []
        for key, definition, settings, initial in [
            ("source", "text", {}, {"text": "a\tb\r\n\tX\rc\td\n"}),
            ("suffix", "text", {}, {"text": "end"}), ("width", "width", zero, None),
            ("expand", "expand", {}, None), ("join", "join", {"separator": "|"}, None)]:
            child = {"key": key, "definition": definitions[definition], "settings": settings}
            if initial is not None:
                child["initial_state"] = initial
            edits.append({"kind": "add", "child": child})
        refs = edit(edits)["refs"]
        edit([{"kind": "connect", "binding": {"source": {"child": source, "port": "value"},
              "target": {"child": target, "port": port}, "order": order, "read": "current"}}
              for source, target, port, order in [("source", "expand", "input", 0),
                  ("width", "expand", "width", 0), ("expand", "join", "parts", 0),
                  ("suffix", "join", "parts", 1)]])

        def request(identity):
            return {"id": identity, "op": "execution.submit", "args": {
                "target": {"node": refs["expand"], "port": "run"}, "inputs": {}, "parent": None,
                "expected_definition": definitions["expand"]["revision"]}}

        failed_command = request("width-zero")
        failed = runtime.invoke(failed_command)
        assert failed["disposition"] == "accepted" and failed["error"] is None
        failure = runtime.inspect(failed["refs"]["execution"])["body"]
        assert failure["status"] == "failed" and failure["outputs"] is None
        assert failure["error"]["code"] == "invalid_selection"
        edit([{"kind": "settings", "child": "width", "settings": {
            **zero, "left": {"kind": "json", "value": 4}}}])
        assert runtime.evaluate({"node": refs["join"], "port": "value"})["value"]["value"].encode("utf-8") == b"a   b\r\n    X\rc   d\n|end"
        original_command = request("corrected-width")
        original = runtime.invoke(original_command)
        assert output(runtime, original)["value"]["value"].encode("utf-8") == b"a   b\r\n    X\rc   d\n"
        command(runtime, "state.compare_set", {"instance": refs["source"],
            "expected_revision": runtime.inspect(refs["source"])["body"]["state_revision"],
            "value": {"text": "next\trow"}})
        revised = runtime.invoke(request("revised-report"))
        assert output(runtime, revised)["value"]["value"] == "next    row"
    with open_workspace(workspace) as runtime:
        assert runtime.invoke(failed_command) == failed
        assert runtime.invoke(original_command) == original
        assert runtime.inspect(failed["refs"]["execution"])["body"] == failure
        assert output(runtime, failed)["error"]["code"] == "execution_unsuccessful"
        assert output(runtime, original)["value"]["value"] == "a   b\r\n    X\rc   d\n"
```

Missing inputs or incompatible tags are refused at admission and create no
occurrence. Check the execution status after acceptance. The failed `width-zero`
execution retains the report and the numeric zero even after the producer changes.
Reading its output returns `execution_unsuccessful`. Preview the corrected Join
value, then use a fresh command ID to retain the new report. Replaying a prior
command returns its prior receipt. Saved-output reads do not evaluate producers
or send connected effects. Join concatenates the literal strings. Expand Tabs
does not interpret templates, escapes or JSON-shaped references.

## Focused verification

From this checkout in PowerShell, build from an owned scratch copy and install
only into a fresh temporary target. These commands leave the shared cache intact:

```powershell
$python = (Get-Command python).Source
$scratch = Join-Path $env:TEMP ('plaina-expandtabs-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path "$scratch/source" -Force | Out-Null
Copy-Item src,docs,tests,examples,pyproject.toml,MANIFEST.in,README.md "$scratch/source" -Recurse
& $python -B -m pip wheel --no-cache-dir --no-index --no-deps --no-build-isolation --wheel-dir "$scratch/wheels" "$scratch/source"
& $python -B -m pip install --no-cache-dir --no-index --no-deps --target "$scratch/installed" "$scratch/wheels/plaina-0.1.0-py3-none-any.whl"
$env:PYTHONPATH = "$scratch/installed"
& $python -B -m pytest tests/test_text_expandtabs.py -q -p no:cacheprovider
```

The suite checks the Python example against the test function body and runs it
against the installed wheel. It rebuilds the candidate in a separate target,
compares installed source and archive bytes, and checks source and artifact
refusals. After reopening the workspace and replaying the commands, it closes
the host and reads the retained executions independently from the released test
database.
Any failed build, missing prerequisite or assertion exits nonzero. Full installed
product qualification belongs to the configured integrator.
