# Prepare the same fields across records

`plaina.json_record_pick` selects one literal field set across a supplied list
without changing row order, removing duplicate rows or modifying original data.

```python
from plaina.json_record_pick import pick_records

records = [{"id": "b", "n": 2, "extra": False},
           {"id": "a", "n": 1, "extra": None}]
assert pick_records(records, ["n", "id"]) == [
    {"n": 2, "id": "b"}, {"n": 1, "id": "a"}]
assert pick_records(records, []) == [{}, {}]
assert pick_records([], ["id"]) == []
```

Both operands must be built-in lists: at most 1024 built-in object records and
1024 unique built-in string keys. Every selected key must exist in every row.
Names such as `"a.b"`, `"a/b"`, `""`, `"0"` and `"__proto__"` are literal fields,
never paths, expressions or references. Present null is distinct from missing.
Selected named objects remain complete objects. Unicode names are not normalized.
The helper preserves selection order; Runtime canonicalizes object field order.
Array order, duplicate rows, JSON scalar types and negative floating zero survive.
Returned nested data is detached from inputs and independently detached across rows.

Before selection, the complete combined `{"records": records, "keys": keys}`
request is validated and detached with public serialization
`Limits(max_bytes=65536, max_depth=16, max_values=16384)`. Unselected fields and
later rows count even with empty keys. The complete tagged result
`{"kind":"json","value": result}` uses the same limits, including envelope
bytes, container levels and value occurrences (object keys count too).
Limits are inclusive. Runtime budgets remain unchanged.

Refusals are atomic `ApiError` records with empty refs/evidence and the fixed
message `Literal JSON record selection rejected the request`:

| Code | Meaning |
| --- | --- |
| `invalid_command` | Wrong operand or row types, subclasses, unsupported values, cycles or nonfinite numbers |
| `invalid_selection` | Duplicate selection, or a missing field in strict Pick |
| `invalid_utf8` | Malformed Unicode anywhere in the request |
| `size_limit` | Row/key count, combined serialization, integer conversion or tagged result budget excess |

No partial or truncated result is returned. Duplicate keys are refused even for
empty records. Complete data validation precedes missing/duplicate selection checks.

## Editable retained composition

Use [FileStore](files.md) commands to retain the actual installed
`plaina.json_record_pick` module bytes: `file.create` with UTF-8 source followed
by `source.capture`. Construct a Code record containing the capture reference,
source SHA256, non-null installed `describe()['artifact_sha256']` and an entrypoint.
`record_pick_definition(code)` detaches that record and selects
`execute_pick_records`; publish with `definition.put`, place and wire using
`graph.edit`. Source and artifact integrity checks belong to Runtime publication.

The definition is pure, declares `effects=[]`, has empty defaults/state and these
ports. All value ports use exactly the existing node library generic JSON schema.

| Port | Direction/mode | Value |
| --- | --- | --- |
| `input` | Required one value input | Tagged JSON record list |
| `keys` | Required one value input | Tagged JSON key list |
| `run` | One action input | Null schema |
| `value` | One value output | Tagged JSON selected record list |

Compose two editable Text nodes, each feeding an existing Decode JSON node:

```text
Text: [{"id":"b","n":2,"extra":false},{"id":"a","n":1,"extra":null}]
  -> Decode JSON -> Record Pick.input
Text: ["n","id"]
  -> Decode JSON -> Record Pick.keys
Record Pick.value -> Encode JSON.input
Record Pick.value -> Projection.input (path setting: tagged JSON ["id"])
```

Encode JSON previews the text
`[{"id":"b","n":2},{"id":"a","n":1}]`; existing
[single-path Projection](json-projection.md) previews tagged JSON `["b","a"]`.
Construction, publication, placement, wiring, edits and `evaluate` preview create
no occurrence or external effect. The retained entrypoint consumes ordinary
Observations and returns `{"value": {"kind":"json","value": selected_rows}}`.

Submit `execution.submit` deliberately to Record Pick's `run` using a fresh command
ID, current `expected_definition`, `inputs: {}` and `parent: null`. One retained
execution records exact inputs and consumed state/definition revisions, including
captured code. Connected consumers do not run as occurrences. Read its output via
`{"kind":"execution_output","execution": execution_ref,"port":"value"}`.

For a correction example, replace the first Text state with
`{"text":"[{\"id\":\"b\",\"n\":2},{\"id\":\"a\"}]"}`
using `state.compare_set` and its current `expected_revision`. A fresh submission
is accepted as work but fails `invalid_selection` because the later row lacks
`n`. It retains the consumed records and null outputs. Restore the original Text
state and submit with another fresh command ID: it succeeds with the two selected
rows above. The earlier failure remains unchanged. Editing keys to `["extra","id"]`
affects only fresh evaluation/runs. Accepted command replay and saved-output reads
do not reevaluate source, create occurrences or replace historical evidence.
Actual workspace close/reopen preserves both successes and failures.

## Check a captured batch before sending

Publish `record_check_definition(code)` from the same captured module as Pick.
It selects `execute_check_records` and keeps Pick's pure behavior, `run`, `input`
and `keys` contracts. Its `value` port returns generic tagged JSON with one issue
per incomplete row. Its `ready` port returns a tagged JSON Boolean, true only
for an empty report. Both empty records and empty keys produce `[]` and `true`.

```python
from plaina.json_record_pick import incomplete_records

rows = [{"id": "r1", "path": None}, {"id": "r2"}, {"path": "b"}, {}]
assert incomplete_records(rows, ["id", "path"]) == [
    {"index": 1, "missing": ["path"]},
    {"index": 2, "missing": ["id"]},
    {"index": 3, "missing": ["id", "path"]}]
```

Indices are zero-based, in input order. Missing names follow the requested order.
Present `null`, `false`, zero and empty strings count as present. The same strict
operand and tagged-result limits apply, including repeated names in the expanded
report. A malformed later row, duplicate key or overflow refuses both outputs;
there is no partial report or default readiness.

Use `source.capture` on the registered manifest and set [Capture Text](capture-nodes.md)'s
`capture` to `{"kind":"capture","value":capture_ref}`. Create a composition with
`entry_action: "run"` and connect these current-value bindings:

```text
Capture Text.value -> Decode JSON.input
Decode JSON.value -> Check.input and Pick.input
Decode JSON (text input: ["id","path"]).value -> Check.keys and Pick.keys
Pick.value -> Send.in.batch
```

Route `$entry.run` to `Send.run` with
`{"source":{"child":"check","port":"ready"},"equals":true}` as the gate.
Use an [external operation](external-nodes.md) with a generic JSON `batch` input;
its capability and preconditions are separate from readiness. Preview `Check.value`
with `POST /api/evaluate` (no command). Submit `Check.run` to retain the report
and its inputs. With the example rows, submitting the composition skips Send
without demanding Pick. Asking Pick directly still fails `invalid_selection`.

Correct the file, capture it again and use `graph.edit` to change Capture Text's
`capture` setting. For example, supply the missing fields with `false`, `"r3"`
and `{"id":"r4","path":""}` respectively. Check now returns `[]` and `true`.
Submit `Pick.run` to retain the projection if desired. Only a fresh composition
submission routes the operation in this workflow. Read the old report through
`execution_output` and inspect the selector and operation inputs after reopening:
their Sources distinguish the two captures. Replaying the accepted command ID
returns the receipt without sending again.

## Execute the example and checks

`tests/test_json_record_pick.py` exercises this composition and correction through
real FileStore/Runtime commands and SQLite reopen. It compares installed module
bytes to candidate bytes and verifies a non-null wheel artifact identity. It also
checks exact input/output observations, consumed revisions, no preview writes,
retained failures, replay without evaluation and inclusive/one-over limits.

Build a wheel from a temporary copy of the checkout with the declared dependency
interpreter and install it with `pip install --no-deps --target <temporary-target>`.
Set `PYTHONPATH` to that target and run from the checkout (never install into the
shared dependency environment):

```powershell
python -B -m pytest tests/test_json_record_pick.py tests/test_incomplete_manifest_rows.py -q -p no:cacheprovider
```

The suite requires installed candidate imports and builds an additional isolated
wheel for provenance checks. To execute only the documented composition and
correction examples, add `-k "editable_composition or editable_later_row"`.
Use `-k test_incomplete_manifest_rows` for the batch checks, including loopback
preview, a separately bound scripted provider and readback without capabilities.
