# Pivot long-form records into a report table

`plaina.table_pivot.pivot_table(request)` turns supplied string observations into
a complete wide table. Supply exactly `records`, `row_key`, `column_key`,
`value_key`, `columns` and `fill`. For example:

```json
{"records":[{"name":"Ada","quarter":"q2","amount":"3"},{"name":"Lin","quarter":"q1","amount":"4"},{"name":"Ada","quarter":"q1","amount":"2"}],"row_key":"name","column_key":"quarter","value_key":"amount","columns":["q1","q2"],"fill":"NA"}
```

The result is exactly
`[["name","q1","q2"],["Ada","2","3"],["Lin","4","NA"]]`.
Rows follow first occurrence of each identity; columns follow the explicit list.
An absent cell uses `fill`; a present empty string remains empty. Empty records
return the header alone. Empty columns are valid only with empty records and
return `[[row_key]]`.

Selectors name literal top-level fields. Dots, slashes, empty strings and distinct
Unicode spellings retain their exact identity. The three selectors must differ;
column labels must be unique and must exclude `row_key`. Every record must have
all three selected fields with string values. Extra fields may contain any valid
built-in JSON and are fully validated even though they do not appear in the table.
There is no aggregation, inference, coercion, trimming or normalization.
This operation does not implement wide-to-long melt, grouping, projection, join
or transpose.

## Compose and publish

`pivot_definition(code)` declares an ordinary pure Python leaf with empty state
and defaults, `effects=[]`, a required one-cardinality generic JSON `input`, a
one-cardinality null-schema `run` action and generic JSON `value` output. Its
schemas match existing Decode JSON, CSV Encode and Records exactly. No runtime
registration or special executor is needed.

The input Value is `{"kind":"json","value":<request>}` and the output Value is
`{"kind":"json","value":<table>}`. The retained entrypoint `execute_pivot`
consumes `{"input":{"value":<Value>,"sources":[]}}` and returns
`{"value":<Value>}`; Runtime supplies real consumed sources.

Wire **editable Text → Decode JSON → Pivot → CSV Encode**, with a second Text
containing `,` connected to CSV Encode's `delimiter`. Connect Pivot's `value` to
Records' `input` for named objects. The example above produces CSV text
`name,q1,q2\r\nAda,2,3\r\nLin,4,NA\r\n` with actual CRLF line endings, and Records
produces `[{"name":"Ada","q1":"2","q2":"3"},{"name":"Lin","q1":"4","q2":"NA"}]`.
CSV Encode owns escaping: a cell containing `line one, "quoted"` followed by CRLF
and `line two` becomes `"line one, ""quoted""\r\nline two"` in CSV. Pivot preserves
the original cell verbatim.

Run this public-command example with an installed wheel. It captures actual
installed module bytes, publishes pinned definitions, previews both consumers,
retains a failed duplicate-cell occurrence, corrects the producer, and reopens
the workspace to read the preserved failure and successful table.

```python
import hashlib
import importlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from plaina.csv_encode import csv_encode_definition
from plaina.definitions import text_definition
from plaina.node_library import node_definition
from plaina.runtime import open_workspace
from plaina.table_pivot import pivot_definition
from plaina.table_records import records_definition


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


request = {"records": [{"name": "Ada", "quarter": "q2", "amount": "3"},
                       {"name": "Lin", "quarter": "q1", "amount": "4"},
                       {"name": "Ada", "quarter": "q1", "amount": "2"}],
           "row_key": "name", "column_key": "quarter", "value_key": "amount",
           "columns": ["q1", "q2"], "fill": "NA"}
table = [["name", "q1", "q2"], ["Ada", "2", "3"], ["Lin", "4", "NA"]]

with TemporaryDirectory() as directory:
    with open_workspace(directory) as runtime:
        root = accepted(runtime, "composition.create", {"name": "Quarter report"})["composition"]
        definitions = {
            "text": publish(runtime, root, "plaina.text", text_definition),
            "decode": publish(runtime, root, "plaina.node_library", lambda c: node_definition(c, "decode_json")),
            "pivot": publish(runtime, root, "plaina.table_pivot", pivot_definition),
            "csv": publish(runtime, root, "plaina.csv_encode", csv_encode_definition),
            "records": publish(runtime, root, "plaina.table_records", records_definition),
        }
        edits = [{"kind": "add", "child": {"key": key, "definition": definitions[name],
                  "settings": {}, **({"initial_state": {"text": value}} if name == "text" else {})}}
                 for key, name, value in [("producer", "text", json.dumps(request)),
                     ("delimiter", "text", ","), ("decode", "decode", None),
                     ("pivot", "pivot", None), ("csv", "csv", None), ("records", "records", None)]]
        for source, target, port in [("producer", "decode", "input"), ("decode", "pivot", "input"),
                ("pivot", "csv", "input"), ("delimiter", "csv", "delimiter"), ("pivot", "records", "input")]:
            edits.append({"kind": "connect", "binding": {
                "source": {"child": source, "port": "value"}, "target": {"child": target, "port": port},
                "order": 0, "read": "current"}})
        nodes = accepted(runtime, "graph.edit", {"composition": root,
            "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": edits})
        assert runtime.evaluate({"node": nodes["csv"], "port": "value"})["value"] == {
            "kind": "text", "value": "name,q1,q2\r\nAda,2,3\r\nLin,4,NA\r\n"}
        assert runtime.evaluate({"node": nodes["records"], "port": "value"})["value"] == {
            "kind": "json", "value": [{"name": "Ada", "q1": "2", "q2": "3"},
                                      {"name": "Lin", "q1": "4", "q2": "NA"}]}

        def edit_producer(value):
            accepted(runtime, "state.compare_set", {"instance": nodes["producer"],
                "expected_revision": runtime.inspect(nodes["producer"])["body"]["state_revision"],
                "value": {"text": json.dumps(value)}})

        duplicate = {**request, "records": request["records"] + [request["records"][0]]}
        edit_producer(duplicate)
        failed_command = {"id": uuid4().hex, "op": "execution.submit", "args": {
            "target": {"node": nodes["pivot"], "port": "run"}, "inputs": {}, "parent": None,
            "expected_definition": definitions["pivot"]["revision"]}}
        failed = runtime.invoke(failed_command)
        assert failed["error"] is None
        failure = runtime.inspect(failed["refs"]["execution"])["body"]
        assert failure["status"] == "failed" and failure["outputs"] is None
        assert failure["error"]["code"] == "invalid_selection"
        edit_producer(request)
        assert runtime.evaluate({"node": nodes["pivot"], "port": "value"})["value"] == {
            "kind": "json", "value": table}
        success = accepted(runtime, "execution.submit", failed_command["args"])
        read_request = {"kind": "execution_output", "execution": success["execution"], "port": "value"}
        original = runtime.read(read_request)
        assert original["value"] == {"kind": "json", "value": table}
    with open_workspace(directory) as runtime:
        assert runtime.read(read_request) == original
        assert runtime.inspect(failed["refs"]["execution"])["body"] == failure
        assert runtime.invoke(failed_command) == failed
```

## Limits and recovery

The request and complete tagged result each use the public strict codec with
`Limits(max_bytes=65536,max_depth=16,max_values=32768)`. Bytes include compact JSON
punctuation, quotes, escaping and UTF-8 encoding. Container nesting and values
(including object keys) count across the whole request, including unused fields.
There may be at most 1,024 records, 256 column labels, 1,023 distinct data rows and
16,384 output cells including the header. Rectangle size is checked before
allocation. Fill expansion can overflow even when the request fits. Results are
detached; failure returns no partial table. Runtime's independent Observation,
retention and cumulative budgets remain unchanged.

Duplicate cells are rejected even when their values agree. Unknown columns,
missing/nonstring selected fields, repeated selectors and duplicate or
header-colliding columns use `invalid_selection`. Unsupported types, subclasses,
cycles, nonfinite numbers and malformed requests use `invalid_command`. Invalid
Unicode uses `invalid_utf8`; resource excess uses `size_limit`. Errors contain no
payloads. Selector values, `fill` and column labels must be strings; wrong types
use `invalid_command`.

Construction, placement, wiring, editing and preview create no occurrences or
downstream effects. Explicit Run retains the exact consumed request, producer
state/definition revisions and result. Retained code identifies its immutable
FileStore capture, digest and installed artifact. The artifact pins public host
dependencies; the capture does not recursively capture a Python environment.
Later producer edits affect fresh preview and new Run only. Saved output and
original evidence remain unchanged after close/reopen.

Missing input (`missing_port`), wrong tagged settings (`invalid_result`), and
malformed/wrong submitted tags (`invalid_command`) are refused before admission.
A well-tagged request with duplicate cells or excessive expansion is admissible:
its accepted Run retains a failed occurrence with null outputs. Inspect status,
not just command acceptance. Reading a failed output returns
`execution_unsuccessful`.

Correct the producer with revision-checked `state.compare_set`, preview, then
submit a fresh command ID. The original failed occurrence remains evidence.
Replaying the accepted command returns the original receipt without evaluation;
changing arguments under the same ID returns `command_conflict`. Downstream
consumers require their own deliberate action to create occurrences or effects.

`tests/test_table_pivot.py` exercises these contracts against an isolated installed
candidate, including actual captures, SQLite reopen, consumer escaping and a
connected scratch sink that stays unchanged throughout preview and Pivot Run.
