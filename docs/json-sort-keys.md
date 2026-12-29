# Order complete records by literal keys or label priority

Use `plaina.json_sort_keys.sort_by_keys(values, keys)` to prepare a report with
primary and secondary ordering. The first listed key is primary. For
`[{"id":"a","team":"x","rank":1},{"id":"b","team":"y","rank":2},
{"id":"c","team":"x","rank":3},{"id":"d","team":"x","rank":3}]`, supply
`[{"path":["team"],"descending":false},{"path":["rank"],"descending":true}]`.
The complete result has IDs `c,d,a,b`. The tied `c,d` records keep source order.

The ordinary editable graph is:

```text
Text -> Decode JSON -> Sort Keys -> Select(path=[0,"id"])
                              \-> Encode JSON
```

Select previews `"c"`; Encode JSON previews the complete ordered report. Creating,
publishing, wiring, editing and previewing create no executions. Explicitly
submit Sort Keys' `run` action to retain an occurrence. Consumers do not run
actions implicitly.

## Review uncertain operations first

For a custom label order, use the separate pure Sort Keys variant
`plaina.json_sort_keys.priority_sort_definition(code)` with the same retained
module as Sort Keys. It selects `execute_priority_sort`. Wire a retained
report collection and an editable list as follows:

```text
Capture Text -> Decode JSON -> input       Sort by Priority -> Project
Text         -> Decode JSON -> priorities
```

Set `path` to `{"kind":"json","value":["native","status"]}`. Enter
`["unknown","accepted","running"]` in Text. With `A:succeeded`, `B:running`,
`C:unknown`, `D:accepted`, `E:unknown`, `F:failed`, the `value` output holds
all six original rows. Project `["request","invocation_id"]` to see
`C,E,D,B,A,F`. Both unknowns keep their
order and status. Unlisted labels share one final group in input order.
This is review order, not execution order: no filtering, queue changes,
scheduling, provider calls, retries or reconciliation.

`sort_by_priority(values, path, priorities)` accepts up to 1,024 rows, one
literal path of up to 32 segments as defined below, and a list of 0..128
distinct strings. Labels match exactly. Duplicate or non-string priorities
give `invalid_command`; a missing or non-string selection gives
`invalid_selection`. Empty priorities keep input order **after** validating
every row. The limits below apply to the combined request
`{"values":values,"path":path,"priorities":priorities}` and complete tagged
result. No partial rows are published.

Correct the Text and preview again with `/api/evaluate`. Explicitly submit
the sort's `run` only to retain that order. Editing priorities later changes
future previews, not the saved output: after reopening, use `/api/read` with
`kind: execution_output`, the original execution reference and port `value`.
Run `python -m pytest tests/test_operation_review_order.py -q` against the
isolated installed wheel to exercise this workflow with scripted replies.

## Multi-key value and node contracts

`values` is a built-in list of at most 1,024 complete JSON values. `keys` is a
built-in list of 1..16 exact objects, each containing only `path` and
`descending`. A path is a built-in list of at most 32 built-in string or
nonnegative integer segments; integer segments have at most 256 bits.
`descending` is exactly a built-in bool. Empty path selects the entire member.
All selectors are validated even for empty input.

Paths are literal: `["a/b","a.b",0,""]` traverses two object keys, an array
index, then an empty object key. `"0"` is an object key; `0` is an array index.
There is no expression interpretation, coercion, default, normalization,
casefold or reference dereferencing. Complete unselected fields survive.

For each key independently, all selected values must be strings or all finite
built-in numbers, excluding bool. Comparisons use public
[`sort_values`](json-sorting.md), with stable passes from the last key to the
first. Integers compare exactly, including adjacent integers above `2**53` and
integers larger than finite floats. Text compares by Unicode code points.
Full ties retain source order in either direction. Integer/float representations
and floating zero signs survive. Results are detached from callers and each
duplicate occurrence is independently owned.

`sort_keys_definition(code)` detaches Code and declarations without source
access or publication. It declares empty object state, empty defaults, pure
behavior, `effects=[]`, required single value inputs `input` and `keys`, single
value output `value`, and a `run` action with cardinality `one` and null schema.
All value ports use the existing generic JSON schema, so Decode JSON can supply
either operand. Supply keys as settings or wire another Decode JSON node.

| Port | Tagged Value example |
| --- | --- |
| `input` | `{"kind":"json","value":[{"team":"x","rank":1}]}` |
| `keys` | `{"kind":"json","value":[{"path":["team"],"descending":false}]}` |
| `value` | `{"kind":"json","value":[{"team":"x","rank":1}]}` |

`execute_sort_keys(context, inputs)` consumes Runtime Observations, each shaped
as `{"value":<tagged Value>,"sources":[...]}`, and returns
`{"value":{"kind":"json","value":<complete ordered list>}}`. Runtime retains
both operands, including the exact supplied key specification, consumed source
and state revisions, definition revision and result. Publish actual candidate
module bytes through FileStore and `definition.put`; capture SHA256 and
installed wheel identity must match. Shared registries need no changes.

## Installed graph example

Run with an installed candidate wheel on `PYTHONPATH`. This example publishes
the actual module sources, creates an editable graph and reopens saved evidence.

```python
import hashlib
import importlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from plaina.definitions import text_definition
import plaina.json_sort_keys as sorting
import plaina.node_library as library
from plaina.runtime import open_workspace


def accepted(runtime, op, args):
    receipt = runtime.invoke({"id": uuid4().hex, "op": op, "args": args})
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


rows = [{"id":"a","team":"x","rank":1}, {"id":"b","team":"y","rank":2},
        {"id":"c","team":"x","rank":3}, {"id":"d","team":"x","rank":3}]
keys = [{"path":["team"],"descending":False}, {"path":["rank"],"descending":True}]
with TemporaryDirectory() as directory:
    with open_workspace(directory) as runtime:
        definitions = {
            "text": publish(runtime, importlib.import_module("plaina.text"), text_definition),
            "sort": publish(runtime, sorting, sorting.sort_keys_definition),
        }
        for operation in ("decode_json", "select", "encode_json"):
            definitions[operation] = publish(runtime, library,
                lambda code: library.node_definition(code, operation))
        root = accepted(runtime, "composition.create", {"name": "Team report"})["composition"]
        children = [
            {"key":"text", "definition":definitions["text"], "settings":{},
             "initial_state":{"text":json.dumps(rows)}},
            {"key":"decode", "definition":definitions["decode_json"], "settings":{}},
            {"key":"sort", "definition":definitions["sort"], "settings":{
                "keys":{"kind":"json","value":keys}}},
            {"key":"select", "definition":definitions["select"], "settings":{
                "path":{"kind":"json","value":[0,"id"]}}},
            {"key":"encode", "definition":definitions["encode_json"], "settings":{}},
        ]
        edits = [{"kind":"add", "child":child} for child in children]
        for source, target in (("text","decode"), ("decode","sort"),
                               ("sort","select"), ("sort","encode")):
            edits.append({"kind":"connect", "binding":{
                "source":{"child":source,"port":"value"},
                "target":{"child":target,"port":"input"}, "order":0,"read":"current"}})
        nodes = accepted(runtime, "graph.edit", {"composition":root,
            "expected_revision":runtime.inspect(root)["body"]["graph_revision"], "edits":edits})
        assert runtime.evaluate({"node":nodes["select"],"port":"value"})["value"] == {
            "kind":"json","value":"c"}
        capture = {"id":uuid4().hex,"op":"execution.submit","args":{
            "target":{"node":nodes["sort"],"port":"run"},
            "expected_definition":definitions["sort"]["revision"],"inputs":{},"parent":None}}
        receipt = runtime.invoke(capture)
        assert receipt["error"] is None
        original = runtime.inspect(receipt["refs"]["execution"])["body"]
        assert original["status"] == "succeeded"
        assert original["inputs"]["keys"]["value"] == {"kind":"json","value":keys}
        request = {"kind":"execution_output","execution":receipt["refs"]["execution"],"port":"value"}
        saved = runtime.read(request)
        assert saved["value"] == {"kind":"json","value":[rows[2],rows[3],rows[0],rows[1]]}
        accepted(runtime, "state.compare_set", {"instance":nodes["text"],
            "expected_revision":runtime.inspect(nodes["text"])["body"]["state_revision"],
            "value":{"text":'[{"id":"new","team":"z","rank":0}]'}})
        fresh = runtime.invoke({**capture,"id":uuid4().hex})
        assert fresh["error"] is None
        fresh_request = {**request,"execution":fresh["refs"]["execution"]}
        assert runtime.read(fresh_request)["value"] == {
            "kind":"json","value":[{"id":"new","team":"z","rank":0}]}
    with open_workspace(directory) as runtime:
        assert runtime.read(request) == saved
        assert runtime.inspect(receipt["refs"]["execution"])["body"] == original
        assert runtime.invoke(capture) == receipt
        assert runtime.read(fresh_request)["value"] == {
            "kind":"json","value":[{"id":"new","team":"z","rank":0}]}
```

The original result remains unchanged by later Text edits. Reading retained
outputs and replaying the exact accepted command return original evidence
without evaluation or another occurrence. Reusing an ID with changed arguments
is a `command_conflict`.

## Limits and recovery

The entire combined request `{"values":values,"keys":keys}` is validated and
detached using public serialization
`Limits(max_bytes=65536,max_depth=16,max_values=16384)`. These inclusive budgets
include containers, object keys, selectors and every unselected or later field.
The complete tagged result is validated with the same limits. Runtime's existing
Observation and cumulative evaluation/execution budgets also apply. No partial
or truncated result is returned, and Python's integer conversion guard stays on.

| ApiError code | Refusal |
| --- | --- |
| `invalid_command` | Malformed types/specifications, negative index, subclass, cycle, unsupported JSON or nonfinite number. |
| `invalid_selection` | Missing path, wrong intermediate container, unsupported selected family or mixed families for a key. |
| `invalid_utf8` | Invalid Unicode anywhere in the combined JSON request. |
| `size_limit` | Row/key/path count, index bit length, byte/depth/value budget or integer conversion limit. |

Errors use the fixed payload-free message `JSON sort keys rejected: <code>`.
A later missing path or malformed unused key rejects the complete request.
An empty key list is a count refusal; empty rows still validate key shape.

Missing inputs or wrong Value tags fail before admission (`missing_port`,
`invalid_result` for settings or `invalid_command` for submission overrides) and
create no occurrence. An upstream Decode JSON error may also refuse admission.
Well-tagged semantic failures instead retain a failed occurrence with exact
inputs, safe error and `outputs: null`. Reading its output returns
`execution_unsuccessful`.

Correct Text with revision-checked `state.compare_set`. Correct keys through
revision-checked `graph.edit` using a settings edit for child `sort` with
`{"keys":{"kind":"json","value":[{"path":["team"],"descending":false},
{"path":["rank"],"descending":true}]}}`. Preview the correction, then explicitly
submit with a fresh command ID. The old failed occurrence remains inspectable,
including after reopening; replaying its original command returns its original
receipt. Editing and submitting are separate actions.

The focused installed-wheel check is `python -m pytest tests/test_json_sort_keys.py -q`
with the isolated installed target on `PYTHONPATH`. It checks literal results,
budgets, actual artifact hash and matching module bytes, real FileStore captures,
graph commands, full persisted execution rows, retained revisions, reopen,
replay, semantic recovery and pre-admission refusal. The retained workflow also
executes CRLF source and verifies exact source bytes and SHA256 through reopen;
source comparisons preserve line endings. See [Runtime](runtime.md)
and [serialization](serialization.md) for shared persistence and codec boundaries.
