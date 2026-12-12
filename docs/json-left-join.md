# Keep a complete roster while adding optional observations

Use `plaina.json_record_join.left_join_records` to enrich every left record with
matching right records. Missing observations produce `right: null`; unrelated
right records are omitted. Both original records remain intact in separate fields.

```python
from plaina.json_record_join import left_join_records

assert left_join_records(
    [{"id": "b"}, {"id": "x"}, {"id": "b"}],
    [{"key": "b", "v": 1}, {"key": "b", "v": 2}],
    "id", "key",
) == [
    {"left": {"id": "b"}, "right": {"key": "b", "v": 1}},
    {"left": {"id": "b"}, "right": {"key": "b", "v": 2}},
    {"left": {"id": "x"}, "right": None},
    {"left": {"id": "b"}, "right": {"key": "b", "v": 1}},
    {"left": {"id": "b"}, "right": {"key": "b", "v": 2}},
]
```

Pairs follow left position, then right position. Duplicate matches expand into
separate pairs with independent mutable copies, including repeated unmatched
left records. Empty left returns `[]`; empty right returns one null-right pair
per valid left row. Every pair has exactly `left` and `right`.

## Exact keys and limits

The [inner join contract](json-record-join.md#helper-contract) also governs left
joins. Both operands must be built-in lists containing built-in JSON objects.
The two keys must be built-in strings selecting literal top-level fields; empty,
dotted, slashed and Unicode names are literal, with no path syntax or coercion.
Every record must contain its selected key, even unmatched/later rows and rows
whose peer is empty. A present null matches present null. A missing key or selected
container refuses `invalid_selection`.

Matching requires identical scalar types. `False`, integer `0`, float `0.0` and
float `-0.0` are distinct, as are `1` and `1.0`. Integers retain full precision;
nonzero finite floats compare exactly. Text is neither trimmed nor normalized.
Complete records, including opaque reference-shaped metadata, are preserved.

Each side and the result admit at most 1024 rows/pairs. Duplicate expansion and
unmatched pairs count together; overflow refuses without truncation or building
the full Cartesian product. The complete combined request
`{"left":left,"right":right,"left_key":left_key,"right_key":right_key}` and complete
tagged output `{"kind":"json","value":pairs}` each use
`Limits(max_bytes=65536,max_depth=16,max_values=16384)`. Wrapper fields, nesting,
UTF-8 bytes and every repeated key/value occurrence count. Runtime admission and
Observation limits remain unchanged.

Malformed rows/types, cycles, unsupported values and nonfinite numbers refuse
`invalid_command`; invalid Unicode refuses `invalid_utf8`; count, byte, depth,
value or integer-conversion overflow refuses `size_limit`. Every error uses the
fixed payload-free message `JSON record join rejected the request`. Correct
invalid input and make a separate call; refusal does not mutate inputs or earlier
results. Invalid data never becomes a null-right row.

## Compose and retain the report

Publish the actual installed `json_record_join.py` bytes through `file.create`
and `source.capture`. Pin the capture, its source SHA-256 and the non-null installed
Runtime artifact SHA-256 in Code. Call `join_definition(code, operation="left")`,
then publish with `definition.put` and place/wire with `graph.edit`. This selects
`execute_left_join(context, inputs)`, which consumes ordinary Runtime Observations.
`join_definition(code)` and `join_definition(code, operation="inner")` retain the
existing `execute_join` behavior and interface.

| Port | Direction | Envelope |
| --- | --- | --- |
| `left`, `right` | Required single value inputs | `{"kind":"json","value":records}` |
| `left_key`, `right_key` | Required single value inputs | `{"kind":"text","value":"literal field"}` |
| `run` | Single action input | Null schema |
| `value` | Single value output | `{"kind":"json","value":pairs}` |

The ordinary leaf is pure with `effects: []`, empty defaults and empty object
state. Generic JSON ports also accept ordinary typed producers directly.

For the example above, put each JSON document in its own editable Text and wire
each through Decode JSON to the corresponding join input. Connect Text keys `id`
and `key`. Wire the join output through existing Select with JSON path `[2]`,
then Encode JSON. The resulting Text is exactly
`{"left":{"id":"x"},"right":null}`. An optional explicit sink can consume that
Text; previewing the report does not execute the sink.

Construction, publication, placement, wiring, editing and repeated previews
create no execution occurrences. Submit `execution.submit` to `run` to retain a
deliberate occurrence, its exact consumed Observations, producer revisions,
captured code and output. Later edits affect a fresh command only. Saved-output
reads and replaying the accepted command after workspace close/reopen do not
evaluate upstream nodes. An admitted malformed JSON payload retains a failed
occurrence with null outputs; correct the producer and submit a fresh command.
The original failure remains available after correction and reopen.

## Verification

From the checkout, use the configured Python interpreter and a fresh temporary
wheel/installation target outside the shared dependency cache. Build with
`pip wheel --no-index --no-deps --no-build-isolation --wheel-dir WHEELS .` and
install with `pip install --no-index --no-deps --no-compile --target TARGET WHEEL`.
Set `PYTHONPATH` to that isolated target, then run:

```text
python -B -m pytest tests/test_json_left_join.py tests/test_json_record_join.py -q -p no:cacheprovider
```

The tests independently check candidate/installed module bytes, artifact identity,
real FileStore captures, public Runtime composition, scratch sink bytes and SQLite
reopen. They exercise complete request/output budgets, typed matching, detached
pairs, optional rows, correction and retained execution evidence.
