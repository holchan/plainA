# Encode string rows as CSV or TSV

`plaina.csv_encode.encode_rows(rows, *, delimiter=',')` turns supplied string
rows into transportable text. It preserves order, duplicate rows/cells, ragged
widths, whitespace, combining characters, astral characters, literal BOM/NUL and
embedded CRLF, LF and CR. Cells are encoded verbatim, including spreadsheet-looking
content such as `=SUM(A1:A2)`, `+1` and `@cmd`. It does not infer headers or types,
trim, stringify, sanitize spreadsheet content or follow references in cell text.
Publication is a separate explicit action.

```python
from plaina.csv_encode import encode_rows

assert encode_rows([
    ["name", "note"], ["Ada", "x,y"], ["Lin", 'say "hi"'],
]) == 'name,note\r\nAda,"x,y"\r\nLin,"say ""hi"""\r\n'
assert encode_rows([["a", "b\tc"]], delimiter="\t") == 'a\t"b\tc"\r\n'
assert encode_rows([]) == ""
assert encode_rows([[]]) == "\r\n"
assert encode_rows([[""]]) == '""\r\n'
```

The escapes in these Python examples denote actual characters. Each row has one
actual CRLF terminator, including the last row. Empty documents, empty rows and
rows containing one empty cell are distinct.

## Dialect and bounds

The standard-library `csv.writer` uses exactly comma or tab as delimiter, double
quote as quote character, `doublequote=True`, `escapechar=None`,
`quoting=csv.QUOTE_MINIMAL` and `lineterminator='\r\n'`. It quotes fields containing
the chosen delimiter, quotes or either CR/LF code point and doubles internal
quotes. A tab inside a comma-delimited cell, or a comma inside a tab-delimited
cell, does not alone require quotes. Embedded newlines stay exact. Determinism
means this dialect's output; encoding decoded rows does not restore an original
CSV document's spelling. This module provides no parser or dialect discovery.

Only built-in lists of built-in row lists containing built-in strict-Unicode
strings are accepted. Subclasses, tuples, iterators, numbers, booleans and null
are rejected without coercion. The inclusive limits are:

| Boundary | Limit |
| --- | --- |
| Rows | 1024 |
| Cells across all rows | 16384 |
| Complete compact strict-JSON request `{"rows": rows, "delimiter": delimiter}` | 65536 UTF-8 bytes |
| Request serialization | `Limits(max_bytes=65536, max_depth=16, max_values=32768)` |
| Raw returned text | 65536 UTF-8 bytes |
| Complete tagged text Value `{"kind":"text","value":text}` | 65536 compact strict-JSON bytes |

The complete request is validated and detached with the public serialization
codec before writing, including later cells and the delimiter on an empty table.
Valid table shapes fit within the depth/value budgets; these budgets still apply
to the combined request. Output accumulation checks both byte budgets before
accepting each writer record. CSV quoting, doubled quotes, row terminators,
Unicode and JSON escaping all count. An excess refuses the operation with no
partial text. The input envelope already prevents raw text from reaching 65536
bytes for this dialect; JSON escaping of quoted output can reach the tagged
Value limit first. Runtime's existing Observation and cumulative retention limits
still apply and include provenance; this module does not enlarge them.

Failures are payload-free `ApiError` records with fixed messages: `invalid_command`
for malformed types/shapes/delimiters, `invalid_utf8` for invalid Unicode and
`size_limit` for resource excess. CSV process configuration, the field-size limit
and registered dialects are unchanged.

## Compose, preview and retain

`csv_encode_definition(code)` declares empty state, no defaults, pure behavior
and no effects. It detaches the supplied retained Code pin and selects the
ordinary `execute_encode` leaf ABI. Construction does not register, read source
or execute anything; [Runtime](runtime.md) validates source and artifact pins at
publication.

| Port | Direction/mode | Envelope |
| --- | --- | --- |
| `input` | in/value, one, required | `{"kind":"json","value":[["name","note"],["Ada","x,y"]]}` |
| `delimiter` | in/value, one, required | `{"kind":"text","value":","}` or `{"kind":"text","value":"\t"}` |
| `run` | in/action, one | null schema |
| `value` | out/value, one | `{"kind":"text","value":"name,note\r\nAda,\"x,y\"\r\n"}` |

The JSON input schema is generic, structurally matching existing Decode JSON.
Row shapes are checked at consumption. The text schemas match Text, Join and
UTF-8 inputs. Connect editable Text containing JSON rows to Decode JSON, then to
CSV Encode, then to existing `encode_text` for UTF-8 octets. CSV text can also feed
Join or an explicit output sink through ordinary value bindings. Connecting a
sink does not submit it. Construction, definition publication, placement, wiring,
state edits and previews create no occurrences or sink effects.

The following installed-package example uses actual FileStore captures and public
commands. It retains only the encoder's own occurrence, edits the same Text and
reopens the original evidence. Use an owned working directory; the example creates
`report-workspace` there.

<!-- retained-csv-example -->
```python
from pathlib import Path
import uuid

import plaina.csv_encode as csv_encode
import plaina.node_library as data
import plaina.text as text
from plaina.definitions import text_definition
from plaina.runtime import open_workspace

def invoke(runtime, op, args, identity=None):
    receipt = runtime.invoke({"id": identity or uuid.uuid4().hex, "op": op, "args": args})
    assert receipt["error"] is None, receipt
    return receipt

def publish(runtime, root, module, declare):
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None, "Install a wheel first"
    file = invoke(runtime, "file.reference", {
        "owner": root, "path": str(Path(module.__file__).resolve())})["refs"]["file"]
    capture = invoke(runtime, "source.capture", {"file": file})["refs"]["capture"]
    source = runtime.inspect(capture)["body"]
    code = {"source": capture, "sha256": source["sha256"],
            "artifact_sha256": artifact, "entrypoint": "unused"}
    ref = invoke(runtime, "definition.put", {"body": declare(code)})["refs"]["definition"]
    return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}

expected = 'name,note\r\nAda,"line one\r\nline two"\r\n'
with open_workspace("report-workspace") as runtime:
    root = invoke(runtime, "composition.create", {"name": "Report"})["refs"]["composition"]
    definitions = {
        "text": publish(runtime, root, text, text_definition),
        "decode": publish(runtime, root, data, lambda code: data.node_definition(code, "decode_json")),
        "csv": publish(runtime, root, csv_encode, csv_encode.csv_encode_definition),
        "utf8": publish(runtime, root, data, lambda code: data.node_definition(code, "encode_text")),
    }
    children = [{"kind": "add", "child": {
        "key": key, "definition": declaration,
        "settings": {"delimiter": {"kind": "text", "value": ","}} if key == "csv" else {},
        **({"initial_state": {"text": '[["name","note"],["Ada","line one\\r\\nline two"]]'}}
           if key == "text" else {}),
    }} for key, declaration in definitions.items()]
    edges = [{"kind": "connect", "binding": {
        "source": {"child": source, "port": "value"},
        "target": {"child": target, "port": "input"}, "order": 0, "read": "current",
    }} for source, target in [("text", "decode"), ("decode", "csv"), ("csv", "utf8")]]
    nodes = invoke(runtime, "graph.edit", {"composition": root,
        "expected_revision": runtime.inspect(root)["body"]["graph_revision"],
        "edits": children + edges})["refs"]
    assert runtime.evaluate({"node": nodes["csv"], "port": "value"})["value"] == {
        "kind": "text", "value": expected}
    capture_command = {"id": "retain-report", "op": "execution.submit", "args": {
        "target": {"node": nodes["csv"], "port": "run"}, "inputs": {}, "parent": None,
        "expected_definition": definitions["csv"]["revision"]}}
    receipt = runtime.invoke(capture_command)
    assert receipt["error"] is None
    read = {"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"}
    original = runtime.read(read)
    assert original["value"] == {"kind": "text", "value": expected}
    evidence = runtime.inspect(receipt["refs"]["execution"])["body"]
    assert evidence["inputs"]["input"]["value"]["value"] == [
        ["name", "note"], ["Ada", "line one\r\nline two"]]
    invoke(runtime, "state.compare_set", {"instance": nodes["text"],
        "expected_revision": runtime.inspect(nodes["text"])["body"]["state_revision"],
        "value": {"text": '[["corrected"]]'}})
    assert runtime.evaluate({"node": nodes["csv"], "port": "value"})["value"]["value"] == "corrected\r\n"
with open_workspace("report-workspace") as runtime:
    assert runtime.read(read) == original
    assert runtime.inspect(receipt["refs"]["execution"])["body"] == evidence
    assert runtime.invoke(capture_command) == receipt
```
<!-- retained-csv-example -->

Saved-output reads and replay of the identical accepted command retrieve retained
text and consumed observations without evaluating the writer or publishing to
consumers. Reusing that identity with different arguments is `command_conflict`.
A fresh explicit encoder `run` after the edit captures the new value. Submitting
a separately authorized sink action consumes its then-current value and owns its
filesystem effect; retaining encoder output alone does not publish a file.

Missing inputs or wrong tags are refused before admission and create no
occurrence. A generic JSON value with a non-row shape, a later non-string cell or
an expanded output exceeding the encoder budget can be admitted and then fail
transformation. That accepted occurrence retains consumed inputs, a fixed error
and null outputs. Reading its saved output reports `execution_unsuccessful`.
Correct the producer with `state.compare_set` and submit a fresh command identity;
the original failed evidence survives correction and reopen. See [node library](node-library.md)
for JSON/UTF-8 leaves and [files](files.md) for the separate publication boundary.
