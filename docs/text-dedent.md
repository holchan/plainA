# Remove a shared Text margin

Use Dedent to prepare pasted indented messages or reports for Join, Template or
UTF-8 encoding. It is an ordinary pure Python node, with no effects, defaults or
mutable state. Connect editable Text `value` to its required `input`, then connect
Dedent `value` to the existing encoder's `input` or Join's ordered `parts`.
The input and output use the existing tagged Text schema, exactly
`{"kind":"text","value": string}`. The `run` input is a single null action.

`dedent_text(value)` removes the longest identical leading sequence of literal
ASCII spaces and tabs shared by all nonblank lines. Empty lines and lines
containing only spaces/tabs remain unchanged and do not determine the margin.
Tabs are characters, never expanded to columns: `"\t a\n\t  b"` becomes
`"a\n b"`, while `" a\n\tb"` stays unchanged. Relative indentation remains.

Only CRLF, lone CR and lone LF are terminators; CRLF counts as one. For example,
`"  alpha\r\n    beta\r  gamma\n"` becomes `"alpha\r\n  beta\rgamma\n"`.
`"  a\r\n \r\n  b"` becomes `"a\r\n \r\nb"`: the blank line keeps its space.
Quoted examples show actual terminators using escapes. Empty and all-blank input
stay unchanged. A missing final terminator stays missing. NUL, astral and
combining characters, U+0085, U+2028, U+2029 and other whitespace are ordinary
content; they are never normalized, trimmed or treated as extra line boundaries.
Repeating Dedent does not change its result.

## Publish, compose and retain

Run the following with an installed wheel from a scratch directory and a new
`dedent-demo` workspace. It captures the actual installed module bytes through
FileStore and pins source and wheel hashes. Publication, placement, wiring,
editing and preview do not submit executions or activate downstream nodes.

```python
import hashlib
import importlib
from pathlib import Path
from uuid import uuid4

from plaina.definitions import text_definition
from plaina.node_library import node_definition
from plaina.runtime import open_workspace
from plaina.text_dedent import dedent_definition


def invoke(runtime, operation, args):
    receipt = runtime.invoke({"id": uuid4().hex, "op": operation, "args": args})
    assert receipt["error"] is None, receipt
    return receipt["refs"]


with open_workspace("dedent-demo") as runtime:
    root = invoke(runtime, "composition.create", {"name": "Report"})["composition"]

    def code(name):
        path = Path(importlib.import_module("plaina." + name).__file__).resolve()
        file = invoke(runtime, "file.reference", {"owner": root, "path": str(path)})["file"]
        capture = invoke(runtime, "source.capture", {"file": file})["capture"]
        return {"source": capture, "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                "artifact_sha256": runtime.describe()["artifact_sha256"], "entrypoint": "unused"}

    def publish(body):
        ref = invoke(runtime, "definition.put", {"body": body})["definition"]
        return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}

    text_code = code("text")
    definitions = {
        "text": publish(text_definition(text_code)),
        "dedent": publish(dedent_definition(code("text_dedent"))),
        "encode": publish(node_definition(code("node_library"), "encode_text")),
        "join": publish(text_definition(text_code, operation="join")),
    }
    edits = []
    for key in definitions:
        child = {"key": key, "definition": definitions[key], "settings": {}}
        if key == "text":
            child["initial_state"] = {"text": "  alpha\r\n    beta\r  gamma\n"}
        edits.append({"kind": "add", "child": child})
    for source, target, port in (("text", "dedent", "input"),
                                 ("dedent", "encode", "input"),
                                 ("dedent", "join", "parts")):
        edits.append({"kind": "connect", "binding": {
            "source": {"child": source, "port": "value"},
            "target": {"child": target, "port": port}, "order": 0, "read": "current"}})
    nodes = invoke(runtime, "graph.edit", {"composition": root,
        "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": edits})
    assert runtime.evaluate({"node": nodes["encode"], "port": "value"})["value"] == {
        "kind": "json", "value": [97,108,112,104,97,13,10,32,32,98,101,116,97,13,103,97,109,109,97,10]}
    assert runtime.evaluate({"node": nodes["join"], "port": "value"})["value"] == {
        "kind": "text", "value": "alpha\r\n  beta\rgamma\n"}
    request = {"id": "retain-report", "op": "execution.submit", "args": {
        "target": {"node": nodes["dedent"], "port": "run"}, "inputs": {}, "parent": None,
        "expected_definition": definitions["dedent"]["revision"]}}
    receipt = runtime.invoke(request)
    assert receipt["error"] is None
    output = {"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"}
    original = runtime.read(output)
    assert original["value"] == {"kind": "text", "value": "alpha\r\n  beta\rgamma\n"}
    invoke(runtime, "state.compare_set", {"instance": nodes["text"],
        "expected_revision": runtime.inspect(nodes["text"])["body"]["state_revision"],
        "value": {"text": "\t revised"}})
    assert runtime.evaluate({"node": nodes["dedent"], "port": "value"})["value"] == {
        "kind": "text", "value": "revised"}
    assert runtime.read(output) == original

with open_workspace("dedent-demo") as runtime:
    assert runtime.read(output) == original
    assert runtime.invoke(request) == receipt
```

The retained occurrence records the exact consumed Text, original capture,
producer state/definition revisions and captured code/topology. A revision-checked
producer edit changes fresh preview and a Run with a new command ID only. Saved
outputs and execution evidence survive close/reopen. Replaying the same accepted
command returns the original receipt without reevaluation; changing arguments
under that ID returns `command_conflict`. Run on Dedent does not Run the encoder,
Join or any effectful consumer. See [Runtime](runtime.md) and [Files](files.md).

## Limits and recovery

Source must be a built-in strict-Unicode `str`, at most 65,536 UTF-8 bytes and
1,024 logical lines. Empty input has zero lines; a trailing terminator creates no
extra empty line. Blank lines count toward the limit. The complete tagged helper
request `{"input":{"kind":"text","value": value}}` and complete output map
`{"value":{"kind":"text","value": result}}` use public
`Limits(max_bytes=65536, max_depth=16, max_values=16384)` serialization.
`execute_dedent(context, inputs)` also validates the entire Runtime observation
map, including its source data, using those limits. JSON punctuation, escaped
characters and provenance consume space; text that fits alone may still fail.
Existing Runtime retention budgets remain in force.

Unsupported types and subclasses return `invalid_command`, invalid Unicode
returns `invalid_utf8`, and resource excess returns `size_limit`. Errors contain
no supplied content. No partial or truncated successful output is returned.
Missing required inputs or malformed tags are refused before admission and
create no occurrence (`missing_port` or `invalid_command`). A well-tagged input
with 1,025 lines can be admitted, then retain a failed occurrence with null
outputs and sanitized `size_limit`. Correct the producer via `state.compare_set`
and submit a fresh command ID; the failed evidence remains readable after reopen.

## Verification

Build a wheel from an owned scratch copy, install it without dependencies into a
private temporary target, and set `PYTHONPATH` to that target. From the candidate
checkout, run using the configured dependency interpreter:

```text
python -B -m pytest tests/test_text_dedent.py -q -p no:cacheprovider
```

The tests require a real installed wheel and compare candidate, wheel and
installed module bytes plus Runtime artifact identity. They exercise real
FileStore captures, SQLite persistence, encoder/Join composition, literal UTF-8
octets, retained revisions, replay/conflict, refusal and failure/correction across
reopen. They leave the shared dependency environment unchanged.
