# Transpose a complete JSON table

Use `plaina.table_transpose.transpose_rows(rows)` to turn supplied rows into
ordered columns. Every row must have the same width. Cells remain complete JSON
values; no header is inferred, scalar converted, reference resolved, row sorted,
cell filled or cell dropped.

```python
from plaina.table_transpose import transpose_rows

assert transpose_rows([
    ["name", "note"], ["Ada", "line one\r\nline two"], ["Lin", ""]
]) == [["name", "Ada", "Lin"], ["note", "line one\r\nline two", ""]]
assert transpose_rows([]) == []
assert transpose_rows([[], []]) == []
```

The CRLF inside that cell is two actual characters in the Python string.
Empty and zero-width tables yield `[]`; the result cannot recover the original
number of zero-width rows. Nested arrays/objects, null, booleans, integer and
floating numbers (including negative floating zero) retain their types and
contents. Reference-shaped JSON objects remain literal objects. Returned cells
are detached from the input and from other cells, including originally shared
containers.

## Node interface and composition

`transpose_definition(code)` detaches the supplied Runtime Code record and sets
its entrypoint to `execute_transpose`. Publish the definition through
`definition.put`; source capture, digest and installed artifact checks still
apply. The node has empty state, no defaults, pure behavior and `effects=[]`:

| Port | Direction/mode | Cardinality | Schema |
| --- | --- | --- | --- |
| `input` | in/value | one, required | generic tagged JSON |
| `run` | in/action | one | null |
| `value` | out/value | one | generic tagged JSON |

The exact input Value envelope is
`{"kind":"json","value":[["name","note"],["Ada","hello"]]}`.
The resulting Value is
`{"kind":"json","value":[["name","Ada"],["note","hello"]]}`.
The retained leaf receives `{"input":{"value":<Value>,"sources":[]}}`
and returns `{"value":<Value>}`. Runtime supplies actual consumed sources.

Wire **editable Text → CSV Decode → Transpose → Select → Encode JSON** using
each producer's `value` and the next node's `input`. CSV Decode also requires
`delimiter: {"kind":"text","value":","}`. Select uses
`path: {"kind":"json","value":[1,1]}`. With the quoted source
`name,note\r\nAda,"line one\r\nline two"\r\nLin,""\r\n`, full columns are the
literal columns above, Select yields `{"kind":"json","value":"line one\r\nline two"}`,
and Encode JSON yields a tagged text whose string content is
`"line one\r\nline two"` (JSON quotes and escaped line endings included).
Existing Decode JSON can replace CSV Decode to supply nested JSON cells.
See [CSV publication and composition](csv-nodes.md#preview-capture-and-reopen)
for the public Text/CSV/Select/Encode setup commands; insert Transpose on the
CSV-to-Select value connection.

Transpose rearranges all complete cells. It does not implement header-to-record
mapping, path projection, array zipping, grouping or flattening.

## Publish, capture, read and reopen

This installed-package example uses the exact public publication, graph, state
revision and retained-output commands. It builds an editable Text → Decode JSON
→ Transpose graph; the CSV composition above uses the same Transpose declaration.

```python
import hashlib
import importlib
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from plaina.definitions import text_definition
from plaina.node_library import node_definition
from plaina.runtime import open_workspace
from plaina.table_transpose import transpose_definition


def accepted(runtime, operation, args):
    receipt = runtime.invoke({"id": uuid4().hex, "op": operation, "args": args})
    assert receipt["error"] is None, receipt
    return receipt["refs"]


def publish(runtime, root, module, builder):
    path = Path(importlib.import_module(module).__file__).resolve()
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None, "Use an installed wheel"
    file = accepted(runtime, "file.reference", {"owner": root, "path": str(path)})["file"]
    capture = accepted(runtime, "source.capture", {"file": file})["capture"]
    code = {"source": capture, "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}
    ref = accepted(runtime, "definition.put", {"body": builder(code)})["definition"]
    return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}


with TemporaryDirectory() as directory:
    with open_workspace(directory) as runtime:
        root = accepted(runtime, "composition.create", {"name": "Table columns"})["composition"]
        definitions = {
            "text": publish(runtime, root, "plaina.text", text_definition),
            "decode": publish(runtime, root, "plaina.node_library", lambda c: node_definition(c, "decode_json")),
            "transpose": publish(runtime, root, "plaina.table_transpose", transpose_definition),
        }
        edits = [{"kind": "add", "child": {"key": key, "definition": definition,
                  "settings": {}, **({"initial_state": {"text": '[["a","b"],["c","d"]]'}}
                                      if key == "text" else {})}}
                 for key, definition in definitions.items()]
        for source, target in [("text", "decode"), ("decode", "transpose")]:
            edits.append({"kind": "connect", "binding": {
                "source": {"child": source, "port": "value"},
                "target": {"child": target, "port": "input"}, "order": 0, "read": "current"}})
        nodes = accepted(runtime, "graph.edit", {"composition": root,
            "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": edits})
        target = {"node": nodes["transpose"], "port": "value"}
        assert runtime.evaluate(target)["value"] == {"kind": "json", "value": [["a", "c"], ["b", "d"]]}
        capture_command = {"id": uuid4().hex, "op": "execution.submit", "args": {
            "target": {"node": nodes["transpose"], "port": "run"}, "inputs": {}, "parent": None,
            "expected_definition": definitions["transpose"]["revision"]}}
        receipt = runtime.invoke(capture_command)
        assert receipt["error"] is None
        execution = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert execution["status"] == "succeeded"
        read_request = {"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"}
        original = runtime.read(read_request)
        accepted(runtime, "state.compare_set", {"instance": nodes["text"],
            "expected_revision": runtime.inspect(nodes["text"])["body"]["state_revision"],
            "value": {"text": '[["revised",false]]'}})
        assert runtime.evaluate(target)["value"] == {"kind": "json", "value": [["revised"], [False]]}
    with open_workspace(directory) as runtime:
        assert runtime.read(read_request) == original
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
        assert runtime.invoke(capture_command) == receipt
```

Construction, publication, placement, wiring, producer edits and preview create
no occurrences or downstream effects. Submit Transpose's `run` deliberately to
retain its own occurrence, exact tagged output and ordered consumed Observations
with producer state, definition and captured source revisions. An accepted
receipt alone does not mean success: inspect `status` and `outputs`.
The installed artifact pins the public host dependencies; a source capture is
not a recursively captured Python environment.

Fresh preview and fresh explicit work use current producer state. Saved-output
reads, reopening and replay of the original command keep the original output
and evidence without evaluating Transpose or activating consumers. The exact
same ID and arguments return the original receipt; different arguments under
that ID return `command_conflict`.

## Limits and correction

The outer table and every row must be built-in lists: 0–1,024 rows, at most 1,024
columns per row, at most 16,384 cells total. Every cell must be supported built-in
JSON. Subclasses, cycles, unsupported values/keys and nonfinite numbers fail
with fixed payload-free `invalid_command`. Unequal widths fail with
`invalid_selection`; invalid Unicode fails with `invalid_utf8`.

The public strict codec validates and detaches the entire table before width
selection or transformation using
`Limits(max_bytes=65536,max_depth=16,max_values=32768)`. It validates the complete
tagged output with the same limits, counting the `kind`/`value` wrapper, quotes,
escapes, UTF-8 bytes, containers and object keys. Codec/count excess fails with
`size_limit`. An input at its limit can exceed the output limit because of the
wrapper or changed row/column overhead. Runtime's independent Observation,
retention and cumulative bounds also apply unchanged. No partial result is
returned, including for later invalid cells following a zero-width row.

Missing required inputs (`missing_port`), wrong tagged settings (`invalid_result`)
and malformed/wrong submitted tags (`invalid_command`) are refused before
admission with no occurrence. A valid generic JSON tag carrying a scalar,
ragged table or excessive table instead reaches the leaf: an explicit submission
is accepted but retains a failed occurrence with null outputs and the safe error.
Reading its output returns `execution_unsuccessful`.

Correct upstream Text with revision-checked `state.compare_set`, preview the
correction and submit explicitly with a fresh ID. The original failed evidence
remains inspectable through close/reopen; replaying its ID does not retry it.
No consumer is activated by correction, preview or capture.

The installed-candidate tests in `tests/test_table_transpose.py` cover both
compositions, strict boundaries, actual FileStore/SQLite retention and connected
scratch-sink inactivity. Existing consumer suites remain unchanged.
