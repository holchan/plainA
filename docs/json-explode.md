# Expand nested items into correlated report rows

`plaina.json_explode` expands a selected list in each supplied object record.
Each row retains the complete parent, its original index, the selected item's
index and its literal value. Empty selected lists contribute no rows in the
default inner mode.

```python
from plaina.json_explode import explode_records

records = [{"id": "a", "items": [10, 20]}, {"id": "b", "items": []},
           {"id": "c", "items": [None]}]
assert explode_records(records, ["items"]) == [
    {"record": {"id": "a", "items": [10, 20]}, "record_index": 0, "item_index": 0, "item": 10},
    {"record": {"id": "a", "items": [10, 20]}, "record_index": 0, "item_index": 1, "item": 20},
    {"record": {"id": "c", "items": [None]}, "record_index": 2, "item_index": 0, "item": None},
]
```

For comparisons that must retain reports with no checks, use the explicit
`explode_records_retaining_empty` function and
`explode_retained_definition` node declaration. They preserve the same
complete parent and order, adding `has_item` to each row. For example, wire two
saved JSON output readers into Collect in order, then expand at `["checks"]`:

| Parent | `record_index` | `item_index` | `has_item` | `item` |
| --- | --- | --- | --- | --- |
| `{"job":"A","checks":[]}` | 0 | `null` | `false` | `null` |
| `{"job":"B","checks":[null,"retain"]}` | 1 | 0 | `true` | `null` |
| `{"job":"B","checks":[null,"retain"]}` | 1 | 1 | `true` | `"retain"` |

Project `["record","job"]` to get `["A","B","B"]`. The original `explode_records`
and `explode_definition` omit A but keep both B rows without `has_item`.
A missing or non-array `checks` field rejects the whole selection in either mode.

This is correlated expansion: source order and duplicates survive. Nested items
remain complete values; there is no recursive flattening or Cartesian pairing.
All returned containers are independent of inputs, other rows and each other,
including an item also present inside its retained parent. JSON-shaped references
remain literal data and are never dereferenced. Unicode keys are not normalized.

Both arguments must be built-in lists: at most 1024 built-in object records and
32 path segments. Segments are exact built-in string keys or nonnegative built-in
integer indices; booleans are not indices. `"a.b"`, `"a/b"`, `""`, `"0"` and
`"__proto__"` name literal keys. Every selected path must exist and end in a
built-in list, including later records. An empty path selects the record itself,
so it fails for any nonempty record input; no records yields an empty report.

Before selection, both complete tagged operands are validated together:
`{"records":{"kind":"json","value":records},"path":{"kind":"json","value":path}}`.
Unused fields, empty selected lists and later records are included. The public
serialization limits are `Limits(max_bytes=65536,max_depth=16,max_values=16384)`.
The complete tagged result `{"kind":"json","value":rows}` uses the same
inclusive limits, including escaped UTF-8 envelope bytes, container depth,
object keys and every repeated parent/value occurrence. Both modes check all
selections and the 1024-row cap first. Each placeholder counts as one row.
Rows are then encoded one at a time within the byte budget. The decoder checks
depth and value count across the complete tagged document before materializing
the detached list. No partial result is returned. Runtime Observation,
provenance and execution budgets remain unchanged.

Failures return a payload-free `ApiError` with the fixed message
`JSON record expansion rejected the request`, empty refs and empty evidence:

| Code | Cause |
| --- | --- |
| `invalid_command` | Wrong operand/record/path types, subclasses, unsupported values, cycles or nonfinite numbers |
| `invalid_selection` | Missing path, wrong container for a segment or a selected value that is not a list |
| `invalid_utf8` | Invalid Unicode anywhere in supplied data or path |
| `size_limit` | Record/path/row count or complete request/result serialization budget exceeded |

The entire operation fails without partial rows. Complete operand validation
precedes selection, so malformed unused data is refused too.

## Editable retained composition and recovery

Use the installed module bytes with public [FileStore](files.md) commands:
`file.create` with UTF-8 source, then `source.capture`. Construct a Code record
with that capture, its source SHA256 and the non-null installed
`runtime.describe()['artifact_sha256']`. `explode_definition(code)` detaches the
record and sets `execute_explode`; publish using `definition.put` and place/wire
using `graph.edit`. Runtime verifies the source digest and installed artifact.

The ordinary Python leaf is pure with `effects=[]`, empty defaults and empty
object state. `input` and `path` are required one-cardinality value inputs;
`value` is a one-cardinality value output. All use exactly the existing generic
tagged JSON schema. `run` is one null-schema action input. No registry is needed.

The installed-wheel test executes this public composition:

```text
Text: [{"id":"a","items":[10,20]},{"id":"b","items":[]},{"id":"c","items":[null]}]
  -> Decode JSON -> Explode (path setting: tagged JSON ["items"])
  -> Select (path setting: tagged JSON [1,"record","id"])
  -> Encode JSON
```

Retain installed `plaina.text`, `plaina.node_library` and `plaina.json_explode`
source bytes. Use `text_definition` for Text and `node_definition` for Decode,
Select and Encode. The Select preview is tagged JSON `"a"`; Encode previews the
literal text `"a"` (including quotes). Construction, publication, placement,
wiring, producer edits and repeated `evaluate` previews create no occurrences
and do not activate connected effectful consumers.

Explicitly submit `execution.submit` to Explode's `run`, with a fresh command ID,
current `expected_definition`, `inputs: {}` and `parent: null`. One execution
retains the complete expansion above, exact consumed inputs, ordered source/state
and definition revisions and pinned code. Read its historical output with
`{"kind":"execution_output","execution":execution_ref,"port":"value"}`.

For the tested recovery example, use `state.compare_set` on Text, supplying its
current `expected_revision` and a `value` object whose `text` field contains the
same document with the last `items` changed to `false`. A fresh submission is
admitted but fails `invalid_selection`, retaining the complete consumed inputs
and null outputs. Restore the original document with another state comparison
and submit a fresh command: the complete expansion succeeds. Earlier successful
output and the admitted failure remain unchanged through actual close/reopen.

A missing required input or wrong tagged input is refused before admission and
creates no occurrence. Exact accepted command replay and saved-output reads after
reopen never evaluate producers or repeat effects. The test connects a real
effectful file-writing sink, verifies no preview/downstream effects, then runs
that sink explicitly and verifies one write and no duplicate on replay.

## Verification

Build a candidate wheel from a scratch copy with the configured dependency
interpreter, install using `pip install --no-deps --target <task-owned-target>`,
and set `PYTHONPATH` to that target. Never install into the shared dependency
environment. Run from this checkout:

```powershell
python -B -m pytest tests/test_json_explode.py tests/test_report_empty_checks.py -q -p no:cacheprovider
```

The suite builds an additional exact candidate wheel in its temporary directory,
installs it into an isolated target, verifies actual module bytes and artifact
identity, and checks that the behavioral tests also import installed candidate
bytes. Use a task-owned `--basetemp` under `C:/tmp/` on Windows. Tests cover literal
oracles, inclusive/one-over counts and serialization budgets, malformed later
operands, detached aliases, real capture/publication, admission versus semantic
failure, correction, database reopen and replay without evaluation.
