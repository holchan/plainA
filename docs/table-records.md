# Named records and ordered string tables

`plaina.table_records.records_from_table(rows)` turns an already decoded string
table into JSON objects. The first row supplies exact field names:

```python
from plaina.table_records import records_from_table

assert records_from_table([
    ["name", "note"], ["Ada", "line one\r\nline two"], ["Lin", ""]
]) == [{"name": "Ada", "note": "line one\r\nline two"}, {"name": "Lin", "note": ""}]
```

No CSV parsing, type inference, trimming, name normalization, padding or dropping
occurs here. Cells must be built-in strict Unicode strings. Exact empty, dotted,
slashed, `__proto__` and Unicode names are ordinary keys; `é` and `e\u0301` remain
different. Duplicate header names (including duplicate empty names) fail even
without data rows. Duplicate records survive as independent objects. Every data
row must have the header width. The entire table is validated and detached before
conversion, including cells in malformed later rows; failure returns no partial
record list.

`[]` has no header and yields `[]`. A header-only table, including `[[]]`, also
yields `[]`. `[[], []]` has a zero-width header and one zero-width data row, so
yields `[{}]`. `[[""], [""]]` instead yields `[{"": ""}]`.

## Ordinary ports and composition

`records_definition(code)` returns a detached, pure Python declaration with empty
defaults/state, `effects=[]` and retained entrypoint `execute_records`. Publishing
the definition verifies the supplied Code source capture, digest and installed
artifact identity. Construction performs no execution or registration.

| Port | Direction | Mode/cardinality | Schema |
| --- | --- | --- | --- |
| `input` | in | value / one, required | generic tagged JSON |
| `value` | out | value / one | generic tagged JSON |
| `run` | in | action / one | null |

Generic tagged JSON means `{"kind":"json","value":...}` with no additional
properties and an unconstrained JSON payload, matching CSV Decode, Select and
Encode JSON. The leaf ABI consumes an input Observation (`value` and ordered
`sources`) and returns `{"value":{"kind":"json","value":[...]}}`.

Wire **Text -> CSV Decode -> Records -> Select -> Encode JSON**. Give CSV Decode
its comma or tab `delimiter` and Select `path={"kind":"json","value":[0,"note"]}`.
For the example above, Select returns the actual string `line one\r\nline two`;
Encode JSON returns text containing `"line one\\r\\nline two"`. A Decode JSON
producer supplying the same row array works too; Records never reparses cells.

## Capture, read, edit and reopen

Run this example using an installed package. It captures actual module sources
through FileStore/public commands and explicitly retains Records alone.

```python
import hashlib
import importlib
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from plaina.csv_nodes import csv_definition
from plaina.definitions import text_definition
from plaina.node_library import node_definition
from plaina.runtime import open_workspace
from plaina.table_records import records_definition


def accepted(runtime, operation, args):
    receipt = runtime.invoke({"id": uuid4().hex, "op": operation, "args": args})
    assert receipt["error"] is None, receipt
    return receipt["refs"]


def publish(runtime, root, module, builder):
    source = Path(importlib.import_module(module).__file__).resolve()
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None, "Use an installed wheel"
    file = accepted(runtime, "file.reference", {"owner": root, "path": str(source)})["file"]
    capture = accepted(runtime, "source.capture", {"file": file})["capture"]
    code = {"source": capture, "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}
    ref = accepted(runtime, "definition.put", {"body": builder(code)})["definition"]
    return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}


with TemporaryDirectory() as directory:
    with open_workspace(directory) as runtime:
        root = accepted(runtime, "composition.create", {"name": "Named records"})["composition"]
        definitions = {
            "text": publish(runtime, root, "plaina.text", text_definition),
            "csv": publish(runtime, root, "plaina.csv_nodes", csv_definition),
            "records": publish(runtime, root, "plaina.table_records", records_definition),
            "select": publish(runtime, root, "plaina.node_library", lambda c: node_definition(c, "select")),
            "encode": publish(runtime, root, "plaina.node_library", lambda c: node_definition(c, "encode_json")),
        }
        edits = [{"kind": "add", "child": {"key": "text", "definition": definitions["text"],
                 "settings": {}, "initial_state": {"text": 'name,note\r\nAda,"line one\r\nline two"\r\n'}}}]
        for key, settings in [("csv", {"delimiter": {"kind": "text", "value": ","}}), ("records", {}),
                              ("select", {"path": {"kind": "json", "value": [0, "note"]}}), ("encode", {})]:
            edits.append({"kind": "add", "child": {"key": key, "definition": definitions[key], "settings": settings}})
        for source, target in [("text", "csv"), ("csv", "records"), ("records", "select"), ("select", "encode")]:
            edits.append({"kind": "connect", "binding": {
                "source": {"child": source, "port": "value"}, "target": {"child": target, "port": "input"},
                "order": 0, "read": "current"}})
        nodes = accepted(runtime, "graph.edit", {"composition": root,
            "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": edits})
        assert runtime.evaluate({"node": nodes["encode"], "port": "value"})["value"] == {
            "kind": "text", "value": '"line one\\r\\nline two"'}
        capture_command = {"id": uuid4().hex, "op": "execution.submit", "args": {
            "target": {"node": nodes["records"], "port": "run"},
            "expected_definition": definitions["records"]["revision"], "inputs": {}, "parent": None}}
        receipt = runtime.invoke(capture_command)
        assert receipt["error"] is None and receipt["disposition"] == "accepted"
        execution = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert execution["status"] == "succeeded"
        assert execution["inputs"]["input"]["value"] == {
            "kind": "json", "value": [["name", "note"], ["Ada", "line one\r\nline two"]]}
        read_request = {"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"}
        saved = runtime.read(read_request)
        assert saved["value"] == {"kind": "json", "value": [{"name": "Ada", "note": "line one\r\nline two"}]}
        accepted(runtime, "state.compare_set", {"instance": nodes["text"],
            "expected_revision": runtime.inspect(nodes["text"])["body"]["state_revision"],
            "value": {"text": "name,note\r\nGrace,revised\r\n"}})
        assert runtime.evaluate({"node": nodes["records"], "port": "value"})["value"] == {
            "kind": "json", "value": [{"name": "Grace", "note": "revised"}]}
    with open_workspace(directory) as runtime:
        assert runtime.read(read_request) == saved
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
        assert runtime.invoke(capture_command) == receipt
```

Publication, placement, wiring, producer edits and preview create no occurrence.
An explicit `run` captures only Records and its consumed Observations; connected
Select, Encode JSON and sinks remain inactive. Saved reads and accepted-command
replay perform no transformation. Original output, consumed source/state/definition
revisions and retained code survive close/reopen; later producer edits affect
fresh preview and fresh explicit commands. Retained code imports public installed
plainA helpers; its artifact pin identifies the host, not an arbitrary recursively
captured environment.

## Bounds and correction

Inclusive bounds: 1,024 built-in row lists, 16,384 total cells, and public
`Limits(max_bytes=65536, max_depth=16, max_values=32768)` for both the entire
input table and complete tagged output. Compact strict UTF-8 JSON punctuation,
escapes, object wrappers and every repeated key count. Input or output expansion
can bind before the cell count. Existing Runtime Observation, command and
cumulative retention limits remain in force. No successful table is truncated.

Nontext cells, subclasses and cycles use fixed payload-free `invalid_command`
errors; invalid Unicode uses `invalid_utf8`; resource excess uses `size_limit`;
duplicate headers and row-width mismatches use `invalid_selection`.

Missing input is refused before admission (`missing_port`); wrong tagged settings
use `invalid_result`, and wrong submitted tags use `invalid_command`. These create
no occurrence. An admissible JSON table with duplicate headers, a ragged row,
nontext later cell or excessive output instead reaches the leaf: explicit work
is accepted and subsequently recorded **failed**, with null outputs. Inspect its
sanitized error; an output read returns `execution_unsuccessful`.

Correct the upstream Text with revision-checked `state.compare_set`, preview, and
submit `run` with a **fresh command ID**. Earlier failed evidence survives. Reusing
the exact accepted command returns its original receipt without evaluation;
changed arguments under that ID return `command_conflict`. No automatic retry or
consumer activation occurs. This transform supplies no file publication or
spreadsheet formula policy.

`tests/test_table_records.py` exercises the examples, literal outputs, limits and
real installed FileStore/SQLite lifecycle. Run against an isolated installed wheel
as described in [development](development.md), alongside `test_csv_nodes.py`,
`test_node_library.py`, `test_serialization.py` and `test_definitions.py`.

## Export selected record fields

`table_from_records(records, columns)` supplies the reverse direction with an
explicit selection. For records `[{"name":"Ada","note":"x,y","extra":false},
{"name":"Lin","note":"say \"hi\"","extra":null}]` and columns `["note","name"]`,
the exact result is `[["note","name"],["x,y","Ada"],["say \"hi\"","Lin"]]`.
The header equals the supplied columns; data rows retain source record order and
that exact column order. Column names are literal, including empty names, dots,
slashes, `__proto__`, and distinct Unicode spellings. Columns are never inferred.
Every selected field must exist and contain a built-in string. No stringification,
padding, CSV parsing or mutation occurs. Omitted fields may contain any valid
built-in JSON value, but their entire contents and all later records are validated
before success. There is no partial table on failure.

Empty records still yield the supplied header: `([], ["name"])` yields
`[["name"]]`, and `([], [])` yields `[[]]`. Two records with no selected columns
yield `[[],[],[]]`. Column syntax, strict Unicode and uniqueness are checked even
without records. Duplicate column names, missing selected fields and selected
nontext values use payload-free `invalid_selection` errors. Malformed built-in
types/subclasses, cycles and nonfinite JSON use `invalid_command`; invalid Unicode
uses `invalid_utf8`; resource and decimal number conversion excess use `size_limit`.
The existing forward Records contract and declaration are unchanged.

`table_definition(code)` declares the ordinary pure `execute_table` leaf with
empty object state, no defaults, `effects=[]`, and a one/null-schema `run` action.
Required single-value inputs `input` (records) and `columns` (selection), and output
`value` all use the generic tagged JSON schema above, matching Decode JSON and
CSV Encode. The retained ABI receives two Observations, each containing a tagged
Value and ordered `sources`, and returns `{"value":{"kind":"json","value":rows}}`.
The Code and declaration are detached; publication verifies their real capture,
digest and installed artifact. Constructing a declaration sends no work.

Inclusive bounds are 1,023 records, 1,024 unique columns and 16,384 output cells
**including the header**. The complete combined request
`{"records":records,"columns":columns}` and complete tagged JSON output each pass
public `Limits(max_bytes=65536,max_depth=16,max_values=32768)`. Omitted fields,
keys, wrappers, compact JSON punctuation, escaping and UTF-8 bytes all count.
These budgets apply together: bytes may bind before row, column, cell or value
counts. Runtime command, Observation and cumulative retention budgets also apply
unchanged; an admissible local helper value need not fit every Runtime command.

### Retain an export without publishing it

Use the capture/publish helpers in the installed example above to publish
`plaina.table_records.table_definition`, `plaina.csv_encode.csv_encode_definition`,
Text, Decode JSON and Encode Text (`node_definition(code, "encode_text")`). Capture
the actual installed modules with FileStore, using the non-null Runtime artifact
identity and each source digest. Publish with `definition.put`, then place/wire
ordinary instances with revision-checked `graph.edit`:

```text
Text (record JSON) -> Decode JSON -> Table.input
Text (column JSON) -> Decode JSON -> Table.columns
Table.value -> CSV Encode.input -> Encode Text.input
```

Give CSV Encode `delimiter={"kind":"text","value":","}` for CSV or `"\t"` for
TSV. In the literal example, CSV preview is the actual text
`note,name<CRLF>"x,y",Ada<CRLF>"say ""hi""",Lin<CRLF>`; Encode Text produces its
literal UTF-8 byte array as tagged JSON. Embedded CRLF, NUL and astral characters
remain actual cell contents. Previewing Table, CSV or UTF-8, editing producers,
publishing, placing and wiring create zero execution occurrences or sink effects.

Submit a separate `execution.submit` targeting **Table.run** with its expected
definition revision, a fresh ID and no explicit inputs when both ports are wired.
Inspect `status="succeeded"`; an accepted receipt alone does not establish a
transformation result. Read `execution_output` for `value` to retain the exact
header/data table and ordered consumed Observations with their actual producer
state, definition and source revisions. CSV/UTF-8 consumers and source/value-wired
sinks remain inactive. File publication is a separately requested effect.

Change either Text producer with revision-checked `state.compare_set`. Fresh
previews and a fresh explicit command use the changed record/column order. Close
and reopen the real workspace: original output and consumed evidence remain
exact, and saved reads or original accepted-command replay evaluate neither the
transform nor upstream nodes and add no occurrences or sink writes. Reusing an
ID with changed arguments is `command_conflict`.

Missing or wrongly tagged inputs are refused before admission as described above.
Admissible JSON with missing/duplicate selected names, selected nontext fields,
wrong record shape or excessive leaf output is instead accepted then recorded
failed with null outputs and a sanitized error. Correct the producer, preview,
and deliberately submit with a fresh ID; retain the old failure evidence.

`tests/test_table_output.py` covers this installed record -> table -> CSV/TSV ->
UTF-8 workflow with literal rows/bytes, real captures, complete SQLite readback,
revision edits, reopen/replay and correction. Run it with `test_table_records.py`,
`test_csv_encode.py`, `test_serialization.py` and `test_definitions.py` against an
isolated installed candidate as described in [development](development.md).

## Report selected nested fields

Use `plaina.table_records.path_table_definition(code)` instead of `table_definition`
when the headings differ from the keys or a cell is inside an object or array.
Capture the installed module as above. Both factories have the same generic JSON
ports and pure `run` action. Path Table takes a list of object records on `input`
and an ordered list on `columns`. For example, supply this JSON payload inside
the `columns` Value:

```json
[
  {"header":"Provider","path":["request","provider_id"]},
  {"header":"Dispatch","path":["dispatch"]},
  {"header":"State","path":["native","status"]}
]
```

1. For each previously submitted operation, place a `saved_output_definition(code, "json")`
   reader with `request` payload `{"execution": <execution Ref>, "port": "evidence"}`.
   Wire both `value` ports to Collect's `items` in report order, then Collect's
   `value` to Path Table's `input`. These are historical observations, not fresh
   provider inspections. An observed dispatch need not mean native success.
2. Preview `value`. For A still running and B succeeded, the result is
   `[["Provider","Dispatch","State"],["A","observed","running"],["B","observed","succeeded"]]`.
   Only selected strings reach the table. The full records, including request
   bodies and notes, remain in consumed input evidence when you run the table.
3. Wire `value` to CSV Encode with comma delimiter and its Text output to
   `retain_text_definition(code)` on `content`. Set `relative_path` to the Text
   `reports/status.csv`. Preview creates neither an execution nor a File. Submit
   Path Table's `run` to save the rows. Separately submit the writer's `run` to
   publish an immutable File and initial capture. Current wires resolve again at
   submission; to publish a particular saved table after edits, put a saved JSON
   reader for that execution's `value` before CSV Encode.

Each entry has exactly `header` (a unique literal string) and `path` (a nonempty
array). `["native.status"]` selects one dotted key, not `["native","status"]`.
`["jobs",0,"name"]` uses the first array element; `"0"` would require an object
key. Boolean, negative and fractional indices are invalid. Empty input still
yields the header. Duplicate headers, missing cells, wrong containers and
nonstring results including null fail the whole selection (`invalid_selection`).
An admitted failed run retains no output rows. Correct the columns and submit
with a fresh ID. Replaying an identical command returns its old receipt; it
does not recompute or republish. Reconcile unknown publication outcomes before
issuing a new command.

`path_table_from_records(records, columns)` applies the same dimension limits as
Table: 1,023 data rows plus the header, 1,024 columns and 16,384 cells including
headings. The combined `{"records":records,"columns":columns}` including ignored
data and the complete tagged JSON result must each fit 65,536 UTF-8 bytes, depth
16 and **16,384 values** including keys and containers. These budgets can bind
before the cell limit, especially when several headings repeat a long field.
The original Table's 32,768-value budget is unchanged.

After reopening, POST `kind="execution_output"`, the table execution Ref and
`port="value"` to `/api/read` for the saved Observation. Inspect that execution
for the consumed records, paths and definition revisions. Read the writer's
`capture` output and then the capture itself to verify the published CSV.
`tests/test_workflow_nested_table.py` exercises this with deterministic injected
providers and an installed wheel, not a live provider service.
