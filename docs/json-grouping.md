# Group supplied records by one or more literal paths

`plaina.json_group` turns supplied JSON records into complete ordered buckets.
Each bucket has exactly `key` and `items`; the items preserve every field and
duplicate record. The node is pure, stateless and available through the ordinary
retained Python leaf interface. Supplied historical records are data, not current
queue or dispatch authority.

```python
from plaina.json_group import group_values

records = [
    {"id": "a", "state": "ready", "extra": None},
    {"id": "b", "state": "held", "extra": False},
    {"id": "c", "state": "ready", "extra": 0},
]
assert group_values(records, ["state"]) == [
    {"key": "ready", "items": [
        {"id": "a", "state": "ready", "extra": None},
        {"id": "c", "state": "ready", "extra": 0},
    ]},
    {"key": "held", "items": [{"id": "b", "state": "held", "extra": False}]},
]
```

## Selection, identity and order

`group_values(values, path)` accepts a built-in list of at most 1024 JSON
members and a built-in list of at most 32 selectors. Each selector is a built-in
strict Unicode string or nonnegative built-in integer of at most 256 bits.
Booleans and subclasses are excluded. String selectors address literal object
keys; integer selectors address array indices. Empty keys, dots, slashes,
`__proto__`, CRLF and NUL have no special interpretation. There is no name
normalization, expression evaluation, reference dereferencing or type inference.
For example, `["details", 0, "state"]` traverses an object, array and object.
An empty path groups scalar members themselves. An empty input produces `[]`,
but still requires a fully valid path.

Every selected value must be null, a built-in bool, strict Unicode string,
built-in integer or finite built-in float. Identity requires identical types
and values, including the sign of floating zero. Thus `False`, `0`, `0.0` and
`-0.0` form four groups; `1` and `1.0` differ, and adjacent integers above float
precision remain distinct. Unicode normalization-distinct strings remain
distinct. Present null is a valid group. A missing key/index, wrong intermediate
container or selected object/array rejects the entire request.

Buckets follow the first occurrence of each scalar. Records inside each bucket
follow their original order, with duplicates preserved. There is no sorting,
counting-only report, key stringification, deduplication or nested grouping.
Inputs, returned results and declarations share no mutable containers.

## Compare provider-local jobs

Two providers can both accept job `J7`. To compare their saved observations,
use `paths_definition(code)` from the same retained `plaina.json_group` source.
It declares a pure, stateless leaf with one `run` action and generic tagged
JSON ports `input`, `paths` and output `value`. The scalar `group_definition`
still takes `path` and returns scalar keys.

1. Run `report` with A, adopt the compatible B definition and run again.
   Explicitly Inspect A's original evidence once. Use a saved JSON reader
   pinned to Inspect's `prior` schema for that wire.
2. For comparison, place three **generic** saved JSON readers. Set each
   `request` to a tagged `{"execution":execution_ref,"port":"evidence"}`
   payload. Wire their `value` outputs to Collect's `items` in the order
   A accepted, B accepted, A running. Connect Collect's `value` to `input`.
3. Supply the following `paths` value directly, or edit its array in Text and
   wire through Decode JSON. Evaluate `value` to preview without an occurrence.

```json
{"kind":"json","value":[["request","provider_id"],["request","operation_id"],["native","handle","job"]]}
```

The first key is `["A","report","J7"]`, with both complete A observations
in order (accepted, running). The second is `["B","report","J7"]`, with B's
accepted observation. No status replaces another. Grouping neither reconstructs
a handle nor invokes, inspects or reconciles a job.

`group_by_paths(values, paths)` takes the untagged arrays. Supply one to eight
distinct literal paths under the same segment limits as `path`. Identity uses
the ordered tuple of typed scalars, including each floating zero's sign, never
joined text. Even a single path returns an array key. `[[]]` groups scalar rows.
An empty or duplicate path list is invalid, even for no rows.

Run to retain the original buckets and consumed Observations. A later row
missing `native.handle` fails the entire selection with `invalid_selection`;
an admitted failure has no outputs. To compare by provider and operation only,
remove the third path and submit a new command ID. That broader key can merge
different jobs. After reopening, read the original execution's `value` to recover
its three-component keys and source revisions. Replaying its identical command
returns its receipt without evaluating the edited selection.

## Complete request and result bounds

Before traversing any member, the complete combined request
`{"values": values, "path": path}` or `{"values": values, "paths": paths}`
is validated and detached through the public
serialization codec using `Limits(max_bytes=65536, max_depth=16,
max_values=16384)`. These inclusive budgets count UTF-8 wire bytes, container
levels and value occurrences, including object keys. Every unselected field and
later record counts. The complete tagged result
`{"kind":"json","value":[{"key":key,"items":[records]}]}` must fit the
same budgets. Repeated scalar bytes and the added bucket/items nesting count;
a valid input can therefore produce an oversized result. Nothing is truncated.
Runtime Observation, admission and retained-execution limits apply unchanged.

Refusals are payload-free `ApiError` records with the fixed message
`Literal JSON grouping rejected the request`. Codes are `invalid_command` for
malformed operands, unsupported types/subclasses, cycles and nonfinite numbers;
`invalid_utf8` for invalid Unicode; `size_limit` for count, selector, byte, depth,
value or number-conversion excess; and `invalid_selection` for traversal or
selected-container failures. A malformed later record fails the complete call,
even if an earlier selection would have failed. No partial result escapes and
no invalid input becomes a successful empty report. Refusal preserves inputs and
earlier results; explicitly correct the data and make a separate call.

## Compose, inspect and capture

Publish the actual installed module source with `file.create` and retain it with
`source.capture`. Supply that capture, its SHA256 and the installed Runtime's
non-null `describe()["artifact_sha256"]` as an ordinary Code record.
`group_definition(code)` detaches Code and selects `execute_group` without
registration, reading, publication or evaluation. Publish with `definition.put`
and place/wire with `graph.edit`. See [Runtime](runtime.md), [Files](files.md)
and [node library](node-library.md).

Group declares empty object state, no defaults and pure behavior with `effects:
[]`. Its required single value inputs are `input` and `path`; its single output
is `value`. Both input records and output use the existing generic envelope
`{"kind":"json","value":payload}`. The path uses Select's existing tagged
array schema, with string/nonnegative integer items. The leaf consumes ordinary
Observations `{"value":envelope,"sources":[...]}`. Its one-cardinality `run`
action has a null schema.

Compose editable Text containing the example document, Text's `value` to Decode
JSON's `input`, and Decode JSON's `value` to Group's `input`. Set Group's `path`
to `{"kind":"json","value":["state"]}` or connect a compatible ordinary
typed path producer. Connect Group's `value` to Select's `input` and set Select's
`path` to `{"kind":"json","value":[0,"items",1,"id"]}`. Preview Group to
inspect the complete buckets above; preview Select to get tagged `"c"`. Connect
Select to Encode JSON to get `{"kind":"text","value":"\"c\""}`.
Supplied table rows also work directly: grouping
`[["a",2,null],["b",1,false],["c",2,0]]` with path `[1]` yields
`[{"key":2,"items":[["a",2,null],["c",2,0]]},{"key":1,"items":[["b",1,false]]}]`.
No table converter is required.

Publication, placement, wiring, request/state edits and successful or refused
`evaluate` previews create no occurrences. A value-connected explicit sink stays
inactive. To capture a grouping, submit `execution.submit` to Group's `run` with
its current definition revision, an explicit command ID, `inputs: {}` and
`parent: null`. Only Group's occurrence is created. Inspect the receipt's
execution reference for `status`, consumed `inputs`, `outputs` and `error`.
Successful evidence includes the complete buckets, ordered input/path
Observations, state and definition revisions, and the captured code identity.
Read saved output with `{"kind":"execution_output","execution":execution_ref,
"port":"value"}`.

Use revision-checked `state.compare_set` to edit upstream Text and a typed path
producer. Fresh previews and fresh explicit command IDs consume new revisions.
Original saved buckets and consumed evidence survive actual workspace close and
reopen. Saved-output reads and replay of an accepted command ID add no evaluation,
occurrence or sink effect. Reusing that ID with different arguments returns
`command_conflict`.

Missing/wrong tags and malformed path schemas are rejected before admission.
A schema-admissible generic scalar input, missing later field, selected container
or transformation budget excess can instead be locally accepted, then retain a
failed occurrence with null outputs and the original consumed inputs. Correct
the source/path and submit a fresh ID. Failed evidence survives reopen and replay;
acceptance alone never means successful transformation. Source digest and
artifact mismatches remain real Runtime refusals.

## Verification

`tests/test_json_group.py` builds and installs a wheel into isolated temporary
directories and checks non-null artifact identity and installed module bytes
against the candidate. Run the behavioral tests themselves with an isolated
candidate target on `PYTHONPATH`; source-tree execution is refused. Use the
declared dependency interpreter and task-owned temporary directories, never
install into shared dependencies. Required command:

```text
C:/wt/.venvs/f6b544f6baafc7423dd9/Scripts/python.exe -B -m pytest tests/test_json_group.py tests/test_node_library.py tests/test_serialization.py tests/test_definitions.py -q -p no:cacheprovider
```

Tests exercise literal complete buckets, public source publication, real
FileStore/SQLite persistence, source integrity, code/state revisions, explicit
correction, close/reopen, replay and an independently read filesystem sink.
With the installed wheel on `PYTHONPATH`, also run
`python -B -m pytest tests/test_workflow_job_groups.py -q -p no:cacheprovider`.
This uses the loopback host and deterministic provider fixtures, not live jobs.
