# Prepare every JSON array batch

`plaina.json_chunk.chunk_values(values, size)` turns one supplied ordered array
into all contiguous nonempty batches of at most `size` members:

```python
from plaina.json_chunk import chunk_values

assert chunk_values(["a", "b", "c", "d", "e"], 2) == [["a", "b"], ["c", "d"], ["e"]]
assert chunk_values([], 2) == []
assert chunk_values(["a", "b"], 1) == [["a"], ["b"]]
assert chunk_values(["a", "b"], 1024) == [["a", "b"]]
```

Chunk prepares complete batch data for later caller choices. Window selects only
one consecutive portion; Flatten removes exactly one array level. Chunk neither
fans out nor schedules work, fetches more data, activates each member, pads,
drops, sorts, wraps nor recursively groups nested cells. Feeding its result to
the shipped Flatten recovers the original complete array.

`values` must be a built-in list of at most 1024 JSON members. `size` must be a
built-in integer from 1 through 1024; booleans, subclasses and integral floats
are refused. Every cell must contain supported built-in JSON data with finite
numbers and string object keys. Unicode, duplicates, nested arrays and objects,
opaque reference-shaped values, null, false, integer/float distinctions and
signed floating zero survive. No references are resolved. Returned containers
are detached from the input and each other. Do not mutate input during a call.

The complete combined request `{"values": values, "size": size}` is validated
and detached before grouping. Every later member is checked even when `size`
exceeds the array length. The entire tagged result
`{"kind":"json","value":[[...],...]}` is validated before success. Both use
public `Limits(max_bytes=65536, max_depth=16, max_values=16384)`. Bytes include
compact UTF-8 JSON punctuation; occurrences count keys, repeated values and
containers. The request adds an object above the array; the result also adds
one batch level. A valid request can therefore fail the output budget. Nothing
is truncated or returned as a partial successful prefix. Runtime observation,
retained-byte, execution and deadline bounds apply independently and unchanged.

Failures raise payload-free `ApiError`: `invalid_command` for malformed types or
size (including zero or 1025), `invalid_utf8` for invalid Unicode, and
`size_limit` for member, byte, depth, value or number-conversion limits. Cycles
and nonfinite numbers are invalid commands. Correct the request rather than
treating refusal as an empty successful batch list.

## Compose, preview and capture

Capture the actual installed `plaina.json_chunk` module bytes through FileStore
and use their retained capture, SHA-256 and the non-null wheel artifact identity
from `runtime.describe()["artifact_sha256"]` as the Code record. Call
`chunk_definition(code)` and publish with public `definition.put`. Construction
only detaches declarations and selects `execute_chunk`; publication verifies
source digest and artifact identity. No registry or special runner is needed.

The declaration is a pure leaf with `effects=[]`, empty object state, no defaults
and one single null-schema `run` action. Its required single value ports use the
same generic tagged JSON schema, including `size`, so ordinary decoded selectors
can connect without a typed adapter:

| Port | Example tagged value |
| --- | --- |
| `input` | `{"kind":"json","value":["a","b","c","d","e"]}` |
| `size` | `{"kind":"json","value":2}` |
| `value` | `{"kind":"json","value":[["a","b"],["c","d"],["e"]]}` |

Publish ordinary Text with `plaina.definitions.text_definition`, and Decode JSON,
Select and Encode JSON with `plaina.node_library.node_definition(code, operation)`
using `decode_json`, `select` and `encode_json`. Each Code record captures its
own installed module. Place and connect nodes with `graph.edit`:

```text
Text '["a","b","c","d","e"]' -> Decode JSON -> Chunk -> Select(path=[1,0]) -> Encode JSON
Text '2'                        -> Decode JSON -> size
```

The Select `path` setting is `{"kind":"json","value":[1,0]}`. Preview Chunk
with `runtime.evaluate({"node": chunk_node, "port": "value"})`: it returns all
three batches. Select returns JSON `"c"`; Encode JSON returns tagged text whose
contents are `"c"`, including the JSON quotes. A separate Chunk → Flatten
connection previews `["a","b","c","d","e"]`.

Construction, publication, placement, wiring, editing and successful or refused
previews create no execution occurrences or downstream effects. To deliberately
retain the prepared batches, submit a fresh command:

```python
args = {
    "target": {"node": chunk_node, "port": "run"},
    "expected_definition": chunk_definition_revision,
    "inputs": {}, "parent": None,
}
receipt = runtime.invoke({"id": "capture-chunks", "op": "execution.submit", "args": args})
request = {"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"}
saved = runtime.read(request)
```

Check the receipt for refusal before reading its execution reference, then
inspect the execution's `status`, `error` and `outputs`. Local acceptance alone
does not establish transformation success. A separate deliberate run retains
only its own occurrence, exact output, code identity and ordered consumed
Observations with producer state and definition/source revisions. Connected
consumers stay inactive. Missing or wrongly tagged inputs fail before admission;
correctly tagged non-array inputs or malformed sizes reach the leaf and retain a
failed occurrence with null outputs.

Revise either Text producer through public `state.compare_set` using its current
`state_revision` and a replacement `{"text": ...}` state. Fresh previews and a
fresh submission ID consume the new array/size. Correct a failed request the same
way; the old failure evidence remains readable. Reusing an accepted command ID
with its original arguments returns its original receipt, even after edits;
conflicting reuse fails with `command_conflict`.

Close the workspace and reopen the same path with `open_workspace`. Read the
saved execution output and inspect its original consumed evidence again. Saved
reads and original accepted-command replay do not evaluate Chunk or upstream
producers, create occurrences or activate effects. They read historical evidence;
a new explicit submission deliberately captures current inputs.
