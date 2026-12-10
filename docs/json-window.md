# Select a consecutive portion of supplied JSON

`plaina.json_window.window_values(values, *, start, count)` returns up to `count`
consecutive members of an already supplied array, beginning at zero-based `start`.
For example:

```python
from plaina.json_window import window_values

rows = ["zero", {"name": "Ada"}, None, False, {"name": "Lin"}]
assert window_values(rows, start=1, count=3) == [{"name": "Ada"}, None, False]
assert window_values(rows, start=4, count=8) == [{"name": "Lin"}]
assert window_values(rows, start=5, count=1) == []
```

Only the actual array end clamps the result. `count=0`, an empty array, and a
start at or beyond the end succeed with `[]`. There is no negative indexing,
stride, wraparound, sorting, per-row activation or implicit fetching. This is
supplied-array selection, not catalogue pagination, history continuation or
provider completion. Reference-shaped objects remain ordinary opaque JSON.

The input must be a built-in list of at most 1024 JSON members. `start` must be a
built-in nonnegative integer with at most 256 bits (maximum `2**256 - 1`). `count`
must be a built-in integer from 0 through 1024. Booleans and subclasses are not
selectors. Huge valid starts return an empty array without conversion to a float
or operating-system/database index.

Every supplied member and both selectors are validated before success, including
unselected later fields and requests for an empty result. Supported members are
exactly built-in null, boolean, integer, finite float, string, list and object
values with built-in string keys. Cycles, subclasses, nonfinite numbers and
invalid Unicode are rejected. Duplicates, Unicode, nested metadata, null, false,
integer versus float values, and signed floating zeros are preserved. Returned
containers are detached from the input and from each other; no input or previous
result changes on failure. Do not mutate inputs during a call.

The combined request `{"values": values, "start": start, "count": count}` and
the complete result each pass through the public JSON serializer with
`Limits(max_bytes=65536, max_depth=16, max_values=16384)`. The request object adds
one container level above the supplied array. Budgets count object keys and each
value occurrence, including duplicates; bytes include JSON punctuation. Neither
oversized requests nor results are truncated. Runtime observation and cumulative
execution limits also apply unchanged.

Failures raise payload-free `ApiError`: `invalid_command` for malformed values or
selectors, `invalid_utf8` for Unicode errors, and `size_limit` for member count,
selector bit/count, byte, depth, value or number-conversion excess. Correct invalid
data instead of treating a failure as an empty successful window.

## Compose and deliberately retain a window

Use `window_definition(code)` with a Code record containing retained installed
`plaina.json_window` module bytes, their SHA-256, and the non-null installed wheel
artifact identity from `runtime.describe()["artifact_sha256"]`. The returned
declaration sets only its detached Code entrypoint to `execute_window`.
Publish it with `definition.put`; that command verifies the retained source and
artifact. Construction reads nothing, registers nothing and evaluates nothing.

The declaration is an empty-state pure leaf with no effects or defaults. It has
three required single value inputs and one single output:

| Port | Tagged value |
| --- | --- |
| `input` | `{"kind":"json","value":[{"name":"Ada"}]}` (generic JSON schema) |
| `start` | `{"kind":"json","value":1}` (integer, minimum zero) |
| `count` | `{"kind":"json","value":2}` (integer, zero through 1024) |
| `value` | `{"kind":"json","value":[...]}` (generic JSON schema) |

The single `run` action has a null schema. Keep the generic input schema: a
well-typed JSON scalar reaches transformation validation and fails visibly;
missing inputs or wrong tagged input types fail before occurrence admission.

Build the ordinary editable chain:

```text
Text -> Decode JSON -> Window(start=1,count=2) -> Select(path=[0,"name"]) -> Encode JSON
```

Publish Text with `plaina.definitions.text_definition`, and Decode JSON, Select
and Encode JSON with `plaina.node_library.node_definition(code, operation)` using
`decode_json`, `select` and `encode_json`. Capture each module's actual installed
bytes for its Code record. Place definitions with `graph.edit` `add` edits, then
connect each `value` output to the next `input`. Place tagged `start`, `count`
and `path` values in the respective instance settings; edit them with ordinary
`graph.edit` `settings` edits. Structural schema matching remains unchanged.

Set Text's state to:

```json
{"text":"[{\"name\":\"Zero\"},{\"name\":\"Ada\"},{\"name\":\"Lin\"},{\"name\":\"Last\"}]"}
```

Preview Window with `runtime.evaluate({"node": window_node, "port": "value"})`.
Its complete result is `[{"name":"Ada"},{"name":"Lin"}]`; Select previews
`"Ada"`, and Encode JSON previews text containing `"Ada"` including JSON quotes.
Publication, placement, wiring, state/settings edits and repeated preview create
no occurrences and activate no downstream effects.

Deliberately capture Window by invoking `execution.submit` with a fresh command
ID and arguments:

```python
args = {
    "target": {"node": window_node, "port": "run"},
    "expected_definition": window_definition_revision,
    "inputs": {}, "parent": None,
}
receipt = runtime.invoke({"id": "capture-window", "op": "execution.submit", "args": args})
assert receipt["error"] is None
request = {"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"}
saved = runtime.read(request)
```

Only Window's own occurrence is retained. Its execution preserves the complete
consumed array, selectors, original Text state revision, definition revisions and
retained code-source evidence. Inspect the execution's `status`, `error` and
`outputs`: an accepted transformation failure retains failed evidence with null
outputs. A successful command receipt alone does not establish leaf success.

Revise Text with `state.compare_set` using its current state revision, then use
a fresh submission ID to capture a new result. Earlier outputs and evidence stay
unchanged, including failures. Close the workspace and reopen the same path with
`open_workspace`; read the saved output request again. Replaying the original
accepted command with the same ID and arguments returns its original receipt
without reevaluation, a new occurrence or effects. Reading saved evidence does
not activate the current graph. Conflicting reuse of an ID fails; use a fresh ID
after correcting the producer.
