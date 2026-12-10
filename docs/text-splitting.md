# Split literal text into a retained JSON list

Use Text → Split → Select → Encode JSON to extract an ordered field from literal
delimited text. Split is an ordinary pure node: preview reads current inputs;
submitting its `run` action deliberately saves one occurrence. Connecting its
value to another node does not activate that node.

## Literal semantics and limits

```python
from plaina.text import split_text

assert split_text("a||b|", "|") == ["a", "", "b", ""]
assert split_text("", ",") == [""]
assert split_text("a\r\nb\r\n", "\r\n") == ["a", "b", ""]
assert split_text("aaaaa", "aa") == ["", "", "a"]
assert split_text("unchanged", "missing") == ["unchanged"]
```

Delimiters are exact, nonoverlapping literal strings. Whitespace, CRLF, combining
characters, astral characters, NULs, duplicates and empty fields are preserved.
There is no regex matching, trimming, newline normalization, type coercion or
empty-field removal. CSV quoting is not interpreted: `"a,b",c` split on `,`
produces `['"a', 'b"', 'c']`.

Both arguments must be built-in strings containing valid Unicode scalars; string
subclasses are rejected. Each argument may contain at most 65,536 UTF-8 bytes.
The separator must be nonempty. The output may contain at most 1,024 fields and
occupy at most 65,536 bytes as compact strict JSON (including brackets, quotes,
commas and escapes). These limits are inclusive; Runtime's observation and
cumulative execution bounds apply as well. A result that exceeds any limit fails
as a whole, without returning a shortened successful list. For example, 1,023
commas yield 1,024 empty fields; 1,024 commas exceed the part limit. Escaped NULs
can exceed the JSON byte bound even when their raw UTF-8 text fits.

Direct validation raises payload-free `ApiError` categories `invalid_command`
for type, Unicode or empty-separator errors and `size_limit` for byte or part
overflow. The existing direct `text`, `join` and `template` contracts are unchanged.

## Compose, preview, capture and reopen

Run the following Python example against an installed candidate wheel in a
scratch working directory. It creates `split-workspace` there. The retained code
records use the actual installed module bytes and wheel identity. See
[development](development.md) for isolated installation and
[runtime](runtime.md) for the public command interface.

```python
from pathlib import Path
from uuid import uuid4
import hashlib
import plaina.text as text_module
import plaina.node_library as json_module
from plaina.definitions import text_definition
from plaina.node_library import node_definition
from plaina.runtime import open_workspace
from plaina.text import split_definition

with open_workspace("split-workspace") as runtime:
    def command(op, args):
        receipt = runtime.invoke({"id": uuid4().hex, "op": op, "args": args})
        assert receipt["error"] is None, receipt
        return receipt["refs"]

    root = command("composition.create", {"name": "Fields"})["composition"]

    def code(module):
        path = Path(module.__file__).resolve()
        file = command("file.reference", {"owner": root, "path": str(path)})["file"]
        capture = command("source.capture", {"file": file})["capture"]
        artifact = runtime.describe()["artifact_sha256"]
        assert artifact is not None, "Use an installed wheel"
        return {"source": capture, "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                "artifact_sha256": artifact, "entrypoint": "unused"}

    def publish(body):
        ref = command("definition.put", {"body": body})["definition"]
        return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}

    text_code, json_code = code(text_module), code(json_module)
    declarations = {
        "text": publish(text_definition(text_code)),
        "split": publish(split_definition(text_code)),
        "select": publish(node_definition(json_code, "select")),
        "encode": publish(node_definition(json_code, "encode_json")),
    }
    edits = [
        {"kind": "add", "child": {"key": "text", "definition": declarations["text"],
            "settings": {}, "initial_state": {"text": "first||last|"}}},
        {"kind": "add", "child": {"key": "split", "definition": declarations["split"],
            "settings": {"separator": {"kind": "text", "value": "|"}}}},
        {"kind": "add", "child": {"key": "select", "definition": declarations["select"],
            "settings": {"path": {"kind": "json", "value": [1]}}}},
        {"kind": "add", "child": {"key": "encode", "definition": declarations["encode"],
            "settings": {}}},
    ]
    for source, target in [("text", "split"), ("split", "select"), ("select", "encode")]:
        edits.append({"kind": "connect", "binding": {
            "source": {"child": source, "port": "value"},
            "target": {"child": target, "port": "input"}, "order": 0, "read": "current"}})
    refs = command("graph.edit", {"composition": root,
        "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": edits})
    assert runtime.evaluate({"node": refs["split"], "port": "value"})["value"] == {
        "kind": "json", "value": ["first", "", "last", ""]}
    assert runtime.evaluate({"node": refs["encode"], "port": "value"})["value"] == {
        "kind": "text", "value": '""'}
    # Publication, placement, wiring and preview have submitted no executions.
    execution = command("execution.submit", {
        "target": {"node": refs["split"], "port": "run"}, "inputs": {}, "parent": None,
        "expected_definition": declarations["split"]["revision"]})["execution"]
    output = {"kind": "execution_output", "execution": execution, "port": "value"}
    original = runtime.read(output)
    assert original["value"] == {"kind": "json", "value": ["first", "", "last", ""]}
    consumed = runtime.inspect(execution)["body"]["inputs"]
    assert consumed["input"]["value"] == {"kind": "text", "value": "first||last|"}
    command("state.compare_set", {"instance": refs["text"],
        "expected_revision": runtime.inspect(refs["text"])["body"]["state_revision"],
        "value": {"text": "changed|value"}})
    assert runtime.evaluate({"node": refs["split"], "port": "value"})["value"] == {
        "kind": "json", "value": ["changed", "value"]}

with open_workspace("split-workspace") as runtime:
    assert runtime.read(output) == original
    assert runtime.inspect(execution)["body"]["inputs"] == consumed
```

Split declares empty state, pure behavior, no effects, required single tagged-text
inputs `input` and `separator`, a null-schema `run` action and a generic tagged-JSON
output `value`. Select uses an array index path such as `[1]`; Encode JSON renders
that selected JSON string, including quotes. `split_definition(code)` detaches its
declaration and selects `execute_split` in the retained source through the ordinary
leaf ABI. Text/Join/Template declarations require no migration or implicit adoption.

For retained file text, deliberately `source.capture` the registered File, then
`runtime.read({"kind": "capture", "capture": capture})`. Its tagged `value` can be
submitted as Split's `input`; Runtime retains the consumed text evidence. Live
File references are not automatically read by this pure transformation. A submitted
tagged value does not carry arbitrary original source lineage from the caller.

## Correct an input without erasing history

Missing inputs or wrong tagged values are refused before admission: the receipt
is rejected and no execution is created. A well-typed empty separator or excessive
result passes input admission, but transformation fails: the receipt records local
acceptance while the saved execution has `status="failed"`, null outputs and a
fixed error. Reading its output reports `execution_unsuccessful`.

Correct the producer's Text state (or the relevant Split input setting), inspect a
fresh preview, then deliberately submit `split.run` with a fresh command ID. Earlier
failed inputs and errors remain inspectable after reopen. Replaying an accepted
command ID returns its original receipt and does not reevaluate Split; changing
the command while reusing that ID returns `command_conflict`.

Saving Split's list captures only that occurrence. Select, Encode JSON and any
value-connected sink stay inactive until separately submitted. There is no
automatic fan-out, external provider or hidden execution owner in this workflow.
