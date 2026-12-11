# Split literal text into a JSON list

Compose **Text → Split → Select → Encode JSON** to select fields from delimited
text. Split is an ordinary pure node with two required tagged-text inputs,
`input` and `separator`, and a generic tagged-JSON `value` output. Select uses a
JSON path such as `[1]` to choose the second field. Encode JSON converts that
selected JSON value to text. A string selection therefore includes JSON quotes
after encoding.

Use `plaina.text.split_text(value, separator)` directly for resolved strings, or
`split_definition(code)` for a retained-source definition. The factory detaches
the supplied code record and chooses `execute_split` through the ordinary Python
leaf ABI. It owns no store or execution loop. Existing Text/Join/Template
declarations and signatures keep their contracts; no adoption or migration is
required. Python leaves are trusted authored code, as described in
[runtime](runtime.md).

## Literal semantics and limits

The delimiter is exact, nonempty and consumed without overlap. No regex, trimming,
newline normalization, coercion or empty-field removal takes place. Unicode is
preserved, including combining characters, astral characters and NUL.

| Input | Separator | JSON list |
| --- | --- | --- |
| `"a||b|"` | `"|"` | `["a","","b",""]` |
| `""` | `","` | `[""]` |
| `"a\r\nb\r\n"` | `"\r\n"` | `["a","b",""]` |
| `"ababa"` | `"aba"` | `["","ba"]` |
| `"\"a,b\",c"` | `","` | `["\"a","b\"","c"]` |
| `" a "` | `"absent"` | `[" a "]` |

Both direct arguments must be built-in strings containing Unicode scalars;
subclasses and unpaired surrogates are refused. Each argument may occupy at most
65,536 UTF-8 bytes. The result may contain at most 1,024 fields and its compact
strict JSON representation may occupy at most 65,536 bytes. JSON escaping and
array punctuation count toward that last limit. For example, a single field of
65,532 ASCII `a` characters reaches it exactly; one more character exceeds it.
Part-count detection uses bounded splitting, and overflow never returns a
truncated successful list. Runtime observation and execution budgets also apply.

Wrong types, invalid Unicode and an empty delimiter raise payload-free
`ApiError` with `invalid_command`. Byte or part overflow raises `size_limit`.
Literal splitting does not interpret CSV quotes or escapes. A list remains one
value; it does not automatically fan out fields or activate downstream nodes.

## Preview, explicitly retain, read and reopen

Run this example from an installed candidate wheel, with an unused `split-demo`
directory in the current working directory. It publishes the actual installed
source through FileStore, places and wires ordinary nodes, previews the selected
field, explicitly runs Split, changes Text state, and reopens the workspace to
read the original saved list. Helper functions only shorten public command shapes.

<!-- split-example -->
```python
import hashlib
import importlib
from pathlib import Path
import uuid

from plaina.definitions import text_definition
from plaina.node_library import node_definition
from plaina.runtime import open_workspace
from plaina.text import split_definition

def command(runtime, op, args):
    receipt = runtime.invoke({"id": uuid.uuid4().hex, "op": op, "args": args})
    assert receipt["error"] is None, receipt
    return receipt["refs"]

def publish(runtime, body):
    ref = command(runtime, "definition.put", {"body": body})["definition"]
    return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}

def code(runtime, root, module):
    path = Path(importlib.import_module(module).__file__).resolve()
    file = command(runtime, "file.reference", {"owner": root, "path": str(path)})["file"]
    capture = command(runtime, "source.capture", {"file": file})["capture"]
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None, "Use an installed wheel"
    return {"source": capture, "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}

def child(key, declaration, settings=None, initial=None):
    value = {"key": key, "definition": declaration, "settings": settings or {}}
    if initial is not None:
        value["initial_state"] = initial
    return {"kind": "add", "child": value}

def wire(source, target, target_port):
    return {"kind": "connect", "binding": {
        "source": {"child": source, "port": "value"},
        "target": {"child": target, "port": target_port}, "order": 0, "read": "current"}}

with open_workspace("split-demo") as runtime:
    root = command(runtime, "composition.create", {"name": "Delimited text"})["composition"]
    text_code = code(runtime, root, "plaina.text")
    text = publish(runtime, text_definition(text_code))
    split = publish(runtime, split_definition(text_code))
    select = publish(runtime, node_definition(code(runtime, root, "plaina.node_library"), "select"))
    refs = command(runtime, "graph.edit", {"composition": root,
        "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": [
            child("text", text, initial={"text": "first\r\n北\r\n"}),
            child("split", split, {"separator": {"kind": "text", "value": "\r\n"}}),
            child("select", select, {"path": {"kind": "json", "value": [1]}}),
            wire("text", "split", "input"), wire("split", "select", "input")]})
    assert runtime.evaluate({"node": refs["select"], "port": "value"})["value"] == {
        "kind": "json", "value": "北"}
    request = {"id": "retain-first-list", "op": "execution.submit", "args": {
        "target": {"node": refs["split"], "port": "run"}, "inputs": {}, "parent": None,
        "expected_definition": split["revision"]}}
    receipt = runtime.invoke(request)
    assert receipt["disposition"] == "accepted" and receipt["error"] is None
    output = {"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"}
    original = runtime.read(output)
    assert original["value"] == {"kind": "json", "value": ["first", "北", ""]}
    command(runtime, "state.compare_set", {"instance": refs["text"], "expected_revision": "s0",
        "value": {"text": "later\r\nsouth"}})
    assert runtime.evaluate({"node": refs["split"], "port": "value"})["value"] == {
        "kind": "json", "value": ["later", "south"]}

with open_workspace("split-demo") as runtime:
    assert runtime.read(output) == original
    assert runtime.invoke(request) == receipt
```
<!-- split-example -->

Publication, placement, wiring, edits and preview create no occurrences. The
explicit `split.run` retains only its own output and consumed input/source
revisions. A value-connected downstream sink remains inactive until explicitly
submitted. Replaying the original accepted request returns its original receipt
without evaluating Split again; changing a request under that ID produces
`command_conflict`. Use a fresh ID for a deliberate new run after editing Text.

To start from file text, reference a file with `file.reference`, retain it with
`source.capture`, and read that capture with
`runtime.read({"kind": "capture", "capture": capture})`. Supply the returned
tagged-text `value` to Split's `input` setting or an explicit submitted input.
The immutable capture preserves exact text even if the external file changes.
An ordinary producer can also return that captured observation through a bound
text port. See [files](files.md) for live-file reads and retention boundaries.

## Correct a refusal or failed run

A missing input or wrong tag is refused before execution admission: there is a
rejected command receipt and no occurrence. Correct the input/binding and submit
a fresh ID. A well-typed empty delimiter or an oversized result passes port
admission but fails during the actual Split transformation: the accepted receipt
names a failed occurrence with `outputs: null`. Inspect that occurrence's error
and inputs; attempting to read its output reports `execution_unsuccessful`.
Correct the producer state (or reduce the input/use a suitable delimiter), preview,
and explicitly run again with a fresh ID. Earlier failed evidence stays intact.
No external provider is involved in this transformation.
