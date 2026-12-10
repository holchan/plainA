# Quoted CSV and TSV records

Use `plaina.csv_nodes.parse_csv(value, delimiter=",")` to turn quoted records
into ordered JSON string rows. Use `csv_definition(code)` to declare the same
operation as an ordinary pure node. Publish its retained source with
`definition.put`, place it with `graph.edit`, then connect
**Text → CSV decode → Select → Encode JSON**. Select with the tagged setting
`path: {"kind":"json","value":[1,1]}` to obtain the second cell of the second row.
The generic JSON output schema matches the existing Select input.

## Dialect and values

Input must be a built-in strict Unicode `str`; subclasses and implicit coercions
are refused. The delimiter is exactly comma (`","`) or tab (`"\t"`). There is no
dialect detection, header inference or type conversion. Fields remain strings,
including whitespace, leading zeros, NUL, literal BOM, combining characters and
astral characters. Row/cell order, duplicate rows, empty cells and ragged widths
are preserved.

The grammar is standard-library `csv.reader` over `io.StringIO(newline="")`,
with `quotechar='"'`, `doublequote=True`, `escapechar=None`,
`skipinitialspace=False`, `quoting=csv.QUOTE_MINIMAL` and `strict=True`.
Quoted delimiters remain inside cells; doubled quotes become one quote.
CRLF, LF and CR inside quoted fields remain exact. Outside quotes, record
separators delimit rows. Empty input yields `[]`; a blank record yields `[[]]`;
a final record terminator adds no phantom row. For example,
`a,"b,c","d""e"\r\n` yields `[["a","b,c","d\"e"]]`.

Unterminated quoted fields and invalid characters after a closing quote fail
without partial results. This is the specified Python dialect: for example,
`a"b,c` has the cells `a"b` and `c`; a quote in an unquoted field is literal.
Record syntax and terminators are parsed rather than retained as original CSV
spelling. The exact original text remains in the consumed input evidence.

The node has required single tagged text value inputs `input` and `delimiter`,
one null-schema `run` action and one single generic tagged JSON output `value`.
For example, the delimiter input is `{"kind":"text","value":"\t"}` and output
is `{"kind":"json","value":[["name","note"],["Ada","hello"]]}`.
The retained leaf ABI receives an Observation for each input (a tagged `value`
plus `sources`) and returns the tagged output. State is empty, behavior is pure
and `effects=[]`. Declaration construction detaches its code record and selects
`execute_decode`; it performs no source read, registration or execution.

## Preview, capture and reopen

Run this example with the candidate installed package. It publishes the actual
CSV, Text and node-library sources through FileStore, previews the composition,
explicitly captures CSV rows, revises Text, and reads/replays the original
occurrence after closing and reopening the workspace.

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


def accepted(runtime, operation, args):
    receipt = runtime.invoke({"id": uuid4().hex, "op": operation, "args": args})
    assert receipt["error"] is None, receipt
    return receipt["refs"]


def publish(runtime, root, module, builder):
    source = Path(importlib.import_module(module).__file__).resolve()
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None, "Use an installed package"
    file = accepted(runtime, "file.reference", {"owner": root, "path": str(source)})["file"]
    capture = accepted(runtime, "source.capture", {"file": file})["capture"]
    code = {"source": capture, "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}
    ref = accepted(runtime, "definition.put", {"body": builder(code)})["definition"]
    return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}


with TemporaryDirectory() as directory:
    with open_workspace(directory) as runtime:
        root = accepted(runtime, "composition.create", {"name": "Quoted records"})["composition"]
        definitions = {
            "text": publish(runtime, root, "plaina.text", text_definition),
            "csv": publish(runtime, root, "plaina.csv_nodes", csv_definition),
            "select": publish(runtime, root, "plaina.node_library", lambda c: node_definition(c, "select")),
            "encode": publish(runtime, root, "plaina.node_library", lambda c: node_definition(c, "encode_json")),
        }
        original_text = 'name,note\r\nAda,"line one\r\nline two"\r\n'
        edits = [{"kind": "add", "child": {"key": "text", "definition": definitions["text"],
                 "settings": {}, "initial_state": {"text": original_text}}}]
        for key, settings in [("csv", {"delimiter": {"kind": "text", "value": ","}}),
                              ("select", {"path": {"kind": "json", "value": [1, 1]}}), ("encode", {})]:
            edits.append({"kind": "add", "child": {"key": key, "definition": definitions[key], "settings": settings}})
        for source, target in [("text", "csv"), ("csv", "select"), ("select", "encode")]:
            edits.append({"kind": "connect", "binding": {
                "source": {"child": source, "port": "value"}, "target": {"child": target, "port": "input"},
                "order": 0, "read": "current"}})
        nodes = accepted(runtime, "graph.edit", {"composition": root,
            "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": edits})
        assert runtime.evaluate({"node": nodes["select"], "port": "value"})["value"] == {
            "kind": "json", "value": "line one\r\nline two"}
        assert runtime.evaluate({"node": nodes["encode"], "port": "value"})["value"] == {
            "kind": "text", "value": '"line one\\r\\nline two"'}
        capture_command = {"id": uuid4().hex, "op": "execution.submit", "args": {
            "target": {"node": nodes["csv"], "port": "run"}, "expected_definition": definitions["csv"]["revision"],
            "inputs": {}, "parent": None}}
        receipt = runtime.invoke(capture_command)
        assert receipt["error"] is None
        execution = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert execution["status"] == "succeeded"
        assert execution["inputs"]["input"]["value"]["value"] == original_text
        read_request = {"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"}
        saved = runtime.read(read_request)
        assert saved["value"] == {"kind": "json", "value": [["name", "note"], ["Ada", "line one\r\nline two"]]}
        accepted(runtime, "state.compare_set", {"instance": nodes["text"],
            "expected_revision": runtime.inspect(nodes["text"])["body"]["state_revision"],
            "value": {"text": "name,note\r\nGrace,revised\r\n"}})
        assert runtime.evaluate({"node": nodes["csv"], "port": "value"})["value"] == {
            "kind": "json", "value": [["name", "note"], ["Grace", "revised"]]}
    with open_workspace(directory) as runtime:
        assert runtime.read(read_request) == saved
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == execution
        assert runtime.invoke(capture_command) == receipt
```

The source capture/digest and installed artifact identity are verified during
publication. Retained CSV code imports only standard-library CSV/I/O and public
plainA helpers from the installed host. The artifact pins that host; the capture
does not recursively retain an arbitrary dependency environment.

Publication, placement, wiring, state edits and preview submit no work. Submit
CSV's `run` to retain only its own occurrence, consumed Observations and output.
The local receipt establishes acceptance; inspect the execution's `status` to
establish success. Connecting Select, Encode JSON or an explicit sink does not
activate them. Retained output is read with `execution_output`; reopening and
reading do not reevaluate CSV. Fresh preview and a fresh command use revised
upstream Text, while the original saved occurrence keeps its consumed revisions.

## Limits and correction

Inclusive limits are 65,536 UTF-8 input bytes, 1,024 rows, 16,384 total cells,
and 65,536 bytes for the complete compact strict JSON row array (including
brackets, quotes and escapes). JSON expansion can reach the output limit before
input reaches its byte limit. The reader is consumed incrementally and stops at
the first excess row/cell; no truncated success is published. Existing Runtime
Observation, envelope and cumulative retention limits also apply. Neither the
global CSV field limit, dialect registry nor Runtime configuration is changed.

Wrong types, unsupported delimiters and CSV grammar errors raise `ApiError`
`invalid_command`; budget excess uses `size_limit`; invalid Unicode uses the
existing public API category `invalid_utf8`. Messages are fixed and contain no
field text, input line or CSV diagnostic. The strict serialization helpers
validate and detach values before publication.

Missing required inputs (`missing_port`), wrong tagged settings (`invalid_result`)
or wrong submitted tagged overrides (`invalid_command`) are refused before
admission and create no occurrence. A well-typed Text can still contain an
unterminated quote, unsupported delimiter or output that exceeds the budget.
Submitting CSV's `run` then returns an accepted receipt but retains a **failed**
execution with a sanitized error and null outputs. Reading that output returns
`execution_unsuccessful`. Correct the producer with `state.compare_set` (or fix
the delimiter setting), preview the corrected result, and explicitly submit with
a **fresh command ID**. The old failure remains inspectable after reopening.
No automatic retry or downstream activation occurs.

Reusing the exact original command ID and arguments returns its original receipt
without reevaluation, even after correction or reopening. Changed arguments under
the same ID return `command_conflict`. Use a fresh ID for every deliberate new
capture, including correction of an accepted but failed transformation.

This node parses records; it provides no spreadsheet formula safety, schema
inference, general RFC conformance guarantee, file refresh, external provider or
browser interface. It neither reads new input files nor publishes output files.
The workflow above uses existing workspace source capture and retention APIs.

Tests in `tests/test_csv_nodes.py` check literal expected rows, limits, real
FileStore/SQLite retention, downstream inactivity, failure recovery and this
executable example. Run them against an isolated installed candidate wheel as
described in [development](development.md), alongside the existing Text,
node-library, serialization and definition consumer suites.
