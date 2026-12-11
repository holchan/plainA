# Order and retain JSON records

Use `plaina.json_sort` to stably order supplied JSON members by one literal
numeric or text field. Complete records survive the transformation. Connect an
editable Text to Decode JSON, then Sort to Select and Encode JSON:

```text
Text -> Decode JSON -> Sort -> Select(path=[0,"id"])
                         \-> Encode JSON
```

For `[{"id":"b","rank":2,"extra":null},{"id":"a","rank":1,"extra":false},
{"id":"c","rank":2,"extra":0}]`, ascending `path=["rank"]` returns the complete
records in ID order `a,b,c`; descending returns `b,c,a`. Select can choose the
first record's ID while Encode JSON serializes the whole ordered report.
Preview, publication, placement, wiring and edits create no executions. Only an
explicit `sort.run` submission retains a sort occurrence. Connected Select,
Encode JSON and file writers remain inactive.

## Values and declarations

`sort_values(values, path, *, descending=False)` returns a detached built-in
list. `values` must be a built-in list with at most 1,024 JSON members. `path`
must be a built-in list with at most 32 segments. A segment is a strict-Unicode
built-in string (an object key) or a nonnegative built-in integer of at most
256 bits (an array index). Booleans and subclasses are refused. Empty path uses
each complete member as its sort key; an empty input still validates selectors.
`descending` must be exactly a built-in bool.

Strings, including dots, slashes, empty keys, `__proto__`, combining characters
and astral characters, are literal. `"0"` selects an object key; `0` selects an
array column. There is no expression evaluation, reference dereferencing,
normalization, casefold, implicit coercion or default for an absent field.

All selected keys must belong to one family: strict-Unicode built-in strings,
or finite built-in int/float numbers excluding booleans. Numbers compare directly;
large integers are never converted to float. Strings compare by Unicode code
points. Both directions preserve the original relative order of equal keys,
including equal integers/floats and positive/negative floating zero. Nested
values, integer/float types and floating zero signs are retained. Runtime's
ordinary JSON normalization may reorder object keys; original document spelling
and whitespace are not preserved.

`sort_definition(code)` uses the existing generic tagged JSON input/output and
Select path shapes, empty state, no defaults, pure behavior and `effects=[]`.
Its required single value inputs are:

| Port | Exact Value envelope |
| --- | --- |
| `input` | `{"kind":"json","value":[{"id":"b","rank":2},{"id":"a","rank":1}]}` |
| `path` | `{"kind":"json","value":["rank"]}` |
| `descending` | `{"kind":"json","value":false}` |

The single output `value` has envelope
`{"kind":"json","value":[{"id":"a","rank":1},{"id":"b","rank":2}]}`.
The `run` input is an action with cardinality `one` and null schema. There is no
implicit descending default in a node placement: supply the tagged boolean.
Structural compatibility follows [the existing node library](node-library.md):
generic JSON outputs connect to `input`; path and boolean producers must declare
the corresponding narrower tagged shape.

The leaf ABI is `execute_sort(context, inputs)`, where each input is an
Observation such as `{"value":{"kind":"json","value":["rank"]},"sources":[]}`.
It returns `{"value":{"kind":"json","value":[...]}}`. Runtime adds ordered
consumed sources and the sort definition revision to the output Observation.

The factory detaches supplied Code and selects `execute_sort`; it does not read
source, register anything or evaluate. Publish a retained capture of the actual
`json_sort.py` bytes, matching SHA256 and installed artifact identity through
`definition.put`. Captured source imports the public installed `plaina.api`,
`plaina.node_library` and `plaina.serialization`; it does not capture a separate
dependency environment. Missing captures, digest mismatches and incompatible
installed artifacts retain Runtime's ordinary refusals.

## Capture, read and reopen

Run this example with an installed candidate wheel on `PYTHONPATH`. It uses
FileStore and public Runtime commands and owns a temporary workspace.

```python
import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from plaina.definitions import text_definition
import plaina.json_sort as sorting
import plaina.node_library as library
import importlib
from plaina.runtime import open_workspace


def accepted(runtime, operation, args):
    receipt = runtime.invoke({"id": uuid4().hex, "op": operation, "args": args})
    assert receipt["error"] is None, receipt
    return receipt["refs"]


def publish(runtime, module, factory):
    data = Path(module.__file__).read_bytes()
    artifact = runtime.describe()["artifact_sha256"]
    assert artifact is not None, "Use an installed wheel"
    code = {"source": runtime.sources.retain(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            "artifact_sha256": artifact, "entrypoint": "unused"}
    ref = accepted(runtime, "definition.put", {"body": factory(code)})["definition"]
    return {"ref": ref, "revision": runtime.inspect(ref)["revision"]}


with TemporaryDirectory() as directory:
    with open_workspace(directory) as runtime:
        definitions = {
            "text": publish(runtime, importlib.import_module("plaina.text"), text_definition),
            "sort": publish(runtime, sorting, sorting.sort_definition),
        }
        for operation in ("decode_json", "select", "encode_json"):
            definitions[operation] = publish(
                runtime, library, lambda code: library.node_definition(code, operation))
        root = accepted(runtime, "composition.create", {"name": "Ranked report"})["composition"]
        document = '[{"id":"b","rank":2,"extra":null},{"id":"a","rank":1,"extra":false},{"id":"c","rank":2,"extra":0}]'
        children = [
            {"key": "text", "definition": definitions["text"], "settings": {},
             "initial_state": {"text": document}},
            {"key": "decode", "definition": definitions["decode_json"], "settings": {}},
            {"key": "sort", "definition": definitions["sort"], "settings": {
                "path": {"kind": "json", "value": ["rank"]},
                "descending": {"kind": "json", "value": False}}},
            {"key": "select", "definition": definitions["select"], "settings": {
                "path": {"kind": "json", "value": [0, "id"]}}},
            {"key": "encode", "definition": definitions["encode_json"], "settings": {}},
        ]
        edits = [{"kind": "add", "child": child} for child in children]
        for source, target in (("text", "decode"), ("decode", "sort"),
                               ("sort", "select"), ("sort", "encode")):
            edits.append({"kind": "connect", "binding": {
                "source": {"child": source, "port": "value"},
                "target": {"child": target, "port": "input"}, "order": 0, "read": "current"}})
        nodes = accepted(runtime, "graph.edit", {"composition": root,
            "expected_revision": runtime.inspect(root)["body"]["graph_revision"], "edits": edits})
        assert runtime.evaluate({"node": nodes["select"], "port": "value"})["value"] == {
            "kind": "json", "value": "a"}
        assert runtime.evaluate({"node": nodes["encode"], "port": "value"})["value"] == {
            "kind": "text", "value": '[{"extra":false,"id":"a","rank":1},{"extra":null,"id":"b","rank":2},{"extra":0,"id":"c","rank":2}]'}
        capture = {"id": uuid4().hex, "op": "execution.submit", "args": {
            "target": {"node": nodes["sort"], "port": "run"},
            "expected_definition": definitions["sort"]["revision"], "inputs": {}, "parent": None}}
        receipt = runtime.invoke(capture)
        assert receipt["error"] is None
        occurrence = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert occurrence["status"] == "succeeded"
        request = {"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"}
        saved = runtime.read(request)
        assert saved["value"] == {"kind": "json", "value": [
            {"id": "a", "rank": 1, "extra": False},
            {"id": "b", "rank": 2, "extra": None},
            {"id": "c", "rank": 2, "extra": 0}]}
        revision = runtime.inspect(nodes["text"])["body"]["state_revision"]
        accepted(runtime, "state.compare_set", {"instance": nodes["text"],
            "expected_revision": revision, "value": {"text": '[{"id":"new","rank":0}]'}})
        fresh = {**capture, "id": uuid4().hex}
        fresh_receipt = runtime.invoke(fresh)
        assert fresh_receipt["error"] is None
        fresh_request = {**request, "execution": fresh_receipt["refs"]["execution"]}
        assert runtime.read(fresh_request)["value"] == {"kind": "json", "value": [{"id": "new", "rank": 0}]}
    with open_workspace(directory) as runtime:
        assert runtime.read(request) == saved
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == occurrence
        assert runtime.invoke(capture) == receipt
        assert runtime.read(fresh_request)["value"] == {"kind": "json", "value": [{"id": "new", "rank": 0}]}
```

Saved-output reads and identical accepted-command replay do not evaluate Sort,
create another occurrence or activate sinks. An ID reused with changed command
arguments returns `command_conflict`. Later Text edits change current evaluation
and fresh occurrences; the original complete result and consumed state/definition
revisions survive close/reopen. Source captures remain independently readable.

## Refusal and correction

Before traversal, the entire combined request
`{"values":values,"path":path,"descending":descending}` is validated and detached
with public serialization `Limits(max_bytes=65536,max_depth=16,max_values=16384)`.
These inclusive budgets include request container/keys, selectors and every
later or unselected field. The complete result is validated too, and ordinary
Runtime Observation and cumulative execution/evaluation limits still apply.
There is no partial or truncated success. Cycles, subclasses, nonfinite values,
invalid Unicode and budget excess are refused. A finite integer whose decimal
conversion exceeds Python's guard is a resource refusal; the guard is not disabled.

| Code | Refusal |
| --- | --- |
| `invalid_command` | Malformed operand/selector types, negative indices, unsupported JSON, cycles or nonfinite numbers. |
| `invalid_selection` | Missing key/index, wrong intermediate container, null/bool/container sort key or mixed numeric/text key families. |
| `invalid_utf8` | Invalid Unicode in a selector, key or any payload field. |
| `size_limit` | Member/selector count, selector integer bits, byte/depth/value budget or number conversion excess. |

Sort's errors use the fixed payload-free message `JSON sort rejected: <code>`.
Unknown or invalid data never becomes an empty successful report. A missing
required port or wrong tagged Value fails Runtime pre-admission: `missing_port`,
`invalid_result` for incompatible settings, or `invalid_command` for incompatible
submission overrides. These refusals create no occurrence. A schema-valid but
malformed later row, mixed key family or excessive request instead permits local
acceptance followed by a **failed** Sort occurrence with the safe error and
`outputs: null`. Its saved-output read returns `execution_unsuccessful`.
An upstream Decode JSON failure can refuse Sort before admission.

Correct Text through revision-checked `state.compare_set`; correct a path through
revision-checked `graph.edit` with `{"kind":"settings","child":"sort","settings":
{"path":{"kind":"json","value":["rank"]},"descending":{"kind":"json","value":false}}}`.
Use the current graph revision and a fresh command ID. Preview to inspect the
correction, then submit `sort.run` with a fresh occurrence ID. Correcting and
calling are separate actions; the old failure evidence remains inspectable.

The focused tests exercise the actual installed source, FileStore, complete SQLite
execution rows, revision changes, reopen, command replay and connected sink bytes.
See [runtime](runtime.md) and [serialization](serialization.md) for the shared
persistence and codec boundaries.
