# Associate records by exact keys

`plaina.json_record_join` associates two supplied, independently ordered JSON
record lists. It returns complete records in separate `left` and `right` fields,
without merging conflicting fields or interpreting reference-shaped data.

```python
from plaina.json_record_join import join_records

assert join_records(
    [{"id": "b", "label": "Bee"}, {"id": "a", "label": "Ada"}],
    [{"request": "a", "answer": "first"}, {"request": "b", "answer": "one"}],
    "id", "request",
) == [
    {"left": {"id": "b", "label": "Bee"}, "right": {"request": "b", "answer": "one"}},
    {"left": {"id": "a", "label": "Ada"}, "right": {"request": "a", "answer": "first"}},
]
```

## Helper contract

`join_records(left, right, left_key, right_key)` accepts built-in lists of at most
1024 built-in JSON objects and built-in strict-Unicode string keys. Keys select
exact top-level fields: empty, dotted, slashed, `__proto__` and Unicode names are
literal. There is no path syntax, normalization, coercion or dereferencing.
Every record must contain its selected field. Its value must be null, a built-in
bool, string, finite int or finite float. Selected containers and missing fields
refuse `invalid_selection`; malformed operands or rows refuse `invalid_command`.

Matching requires identical built-in types: null matches present null, `False`
differs from `0`, and `1` differs from `1.0`. Floating `0.0` and `-0.0` differ by
sign; finite nonzero floats compare exactly, without converting integers to
floats. Adjacent integers above floating-point precision remain distinct.

Output is a detached list of objects containing exactly `left` and `right`.
Pairs follow left input position, then matching right input position. Duplicate
keys and duplicate records produce every corresponding pair. Unmatched rows are
omitted. Empty and no-match requests return `[]` only after validating the whole
request, including both keys, all unmatched/later records and the nonempty side
when the other side is empty. Missing never means null; invalid never means empty.
Inputs, outputs and individual paired records share no mutable nested contents.

Before matching, public serialization validates and detaches the combined
`{"left": left, "right": right, "left_key": left_key, "right_key": right_key}`
request with `Limits(max_bytes=65536, max_depth=16, max_values=16384)`.
The complete tagged result `{"kind":"json","value":pairs}` uses the same limits.
Wrapper nesting, field names, repeated records, UTF-8 bytes and every value/key
occurrence count. More than 1024 result pairs refuses at the first detected
excess; no full Cartesian expansion, prefix, truncation or fallback result is
returned. Runtime Observation, evaluation and admission limits apply unchanged.

Cycles, subclasses, unsupported data, nonfinite numbers and invalid Unicode
anywhere refuse the request. Errors have a fixed payload-free message,
`JSON record join rejected the request`: `invalid_command`, `invalid_selection`,
`invalid_utf8`, or `size_limit` (count, bytes, depth, values or integer conversion).
A refused call preserves caller data and earlier results; a corrected separate
call can succeed.

## Ordinary retained leaf

Publish the actual installed `json_record_join.py` UTF-8 bytes through
`file.create`, capture through `source.capture`, and form an ordinary Code record
with `source`, source `sha256`, non-null installed Runtime `artifact_sha256`, and
an entrypoint. `join_definition(code)` detaches Code and selects `execute_join`.
Construction reads, registers, publishes and evaluates nothing. Publish the
returned definition through `definition.put` and place/wire through `graph.edit`.
Source digest and installed artifact identity checks remain in force.

| Port | Direction | Envelope / meaning |
| --- | --- | --- |
| `left`, `right` | Required single value inputs | `{"kind":"json","value":records}` |
| `left_key`, `right_key` | Required single value inputs | `{"kind":"text","value":"literal field"}` |
| `run` | Single action input | Null schema |
| `value` | Single value output | `{"kind":"json","value":pairs}` |

JSON/Text port schemas structurally match the existing generic node library and
Text nodes; record-list payload shape is checked at consumption. The retained ABI
`execute_join(context, inputs)` consumes Observations
`{"value": envelope, "sources": [...]}` and returns `{"value": tagged_result}`.
The definition is pure, has `effects: []`, empty defaults and empty object state.
An ordinary typed state producer can supply records directly without parsing.

## Editable report and historical evidence

Use independently editable Text producers containing these documents:

```json
[{"id":"b","label":"Bee"},{"id":"a","label":"Ada"},{"id":"b","label":"Again"},{"id":"x","label":"Unmatched"}]
```

```json
[{"request":"a","answer":"first"},{"request":"b","answer":"one"},{"request":"b","answer":"two"}]
```

Connect each Text `value` through an existing Decode JSON node to Join `left` and
`right`. Connect ordinary Text key producers containing `id` and `request` to
`left_key` and `right_key`. The five complete pairs are Bee/one, Bee/two,
Ada/first, Again/one, Again/two, in that order. Connect Join `value` to existing
Select `input`, set its `path` to `{"kind":"json","value":[2,"left","label"]}`,
then connect Select `value` to existing Encode JSON `input`. Preview yields the
selected JSON string `Ada` and encoded Text `"Ada"` (including quote characters).

Publication, placement, wiring, edits and repeated successful/refused `evaluate`
previews create no execution occurrences. A consumer connected only by value
remains inactive. Submit only Join `run` with `execution.submit`, its current
`expected_definition`, `inputs: {}`, `parent: null`, and a deliberate command ID.
Inspect the resulting execution for `status`, `inputs`, `outputs` and `error`;
local acceptance alone is not transformation success. Only Join gets an
occurrence. It retains all five complete pairs, exact consumed left/right/key
Observations, producer state/definition revisions and captured code identities.
Direct Text inputs also retain source captures at acceptance.

Read the saved output through
`{"kind":"execution_output","execution":execution_ref,"port":"value"}`.
Revise both Text documents and both key producers through revision-checked
`state.compare_set`. A fresh preview and deliberate fresh command ID consume the
new values. Close/reopen the actual workspace: the first output and consumed
revisions remain exact. Saved-output reads and original accepted-command replay
perform no upstream/join evaluation or consumer effect. Different arguments under
that original ID refuse `command_conflict`. Only a separately deliberate sink
run writes report bytes.

Missing/wrong tags refuse before admission. Admissible tagged scalar-list/row,
missing/container-key, pair-count and result-expansion failures reach the leaf:
current preview refuses, while explicit Join submission is locally accepted and
retains a failed occurrence with null outputs. Correct the same producer and key
state and submit a fresh ID. The original failure survives reopen and replay.

Matching an old record ID associates supplied data. It does not authenticate a
claimed status, provider result, authorization or current completion. The join
performs no provider/network operation, queue claim, reconciliation, File read,
publication or per-record action.

## Verification

`tests/test_json_record_join.py` builds/installs an isolated candidate wheel,
checks non-null Runtime artifact identity and independently compares installed
join, Text and node-library bytes with candidate source. Run the behavioral tests
with that isolated target on `PYTHONPATH`, using the configured Python interpreter:

```text
python -B -m pytest tests/test_json_record_join.py tests/test_json_filter.py tests/test_node_library.py tests/test_serialization.py tests/test_definitions.py -q -p no:cacheprovider
```

Build with `pip wheel --no-index --no-deps --no-build-isolation --wheel-dir WHEELS .`
and install with `pip install --no-index --no-deps --no-compile --target TARGET WHEEL`,
where WHEELS and TARGET are fresh task-owned temporary directories. Never install
into a shared dependency environment. Tests exercise actual FileStore, public
Runtime commands, independent SQLite preimages, scratch sink bytes and reopen.
