# Prepare JSON batches within a byte limit

`plaina.json_byte_batches.batch_by_bytes(values, max_bytes)` partitions one
ordered array into every maximal contiguous nonempty batch that fits the supplied
limit. Each batch is measured as its own compact UTF-8 JSON array using public
`plaina.serialization.encode_json`, including brackets, commas, quotes and escapes.
The outer collection and tagged envelope do not count against this per-batch limit.

```python
from plaina.json_byte_batches import batch_by_bytes

assert batch_by_bytes([1, 22, 333], 6) == [[1, 22], [333]]
assert batch_by_bytes([1, 22, 333], 5) == [[1], [22], [333]]
assert batch_by_bytes(["é", "a"], 6) == [["é"], ["a"]]
assert batch_by_bytes([], 2) == []
```

`["é"]` occupies six UTF-8 bytes. A five-byte limit refuses that member, even
after earlier members fit. `['\x00']` encodes as `["\u0000"]`, consuming ten
bytes. Exact equality fits; one byte over fails. A batch cannot accept the next
member without exceeding its limit. Every supplied member appears once in order.
Nested arrays and objects stay intact; null, false, duplicate values, integer and
float distinctions, and signed floating zero survive. Reference-shaped objects
remain literal data. Results are detached from inputs and other occurrences of
the same input container. Do not mutate input during a call.

`values` must be a built-in list with at most 1024 JSON members. `max_bytes` must
be a built-in integer from 2 through 65536 inclusive. Booleans, subclasses,
integral floats and implicit coercion are refused. All members, including later
members, must contain supported built-in JSON values with finite numbers and
string object keys.

Both the complete combined request `{"values": values, "max_bytes": max_bytes}`
and complete tagged result `{"kind":"json","value":[[...],...]}` are validated
and detached with public `Limits(max_bytes=65536, max_depth=16, max_values=16384)`.
These aggregate limits include syntax and envelopes, independently of the
per-batch limit. Object keys, containers and repeated values count as occurrences.
The extra batch level can exceed depth or value limits even when the request
fits. Many small batches can exceed the aggregate byte limit. No successful
prefix or truncated output is returned.

Payload-free `ApiError` codes are `invalid_command` for malformed arguments,
unsupported JSON types, cycles or nonfinite numbers; `invalid_utf8` for invalid
Unicode; and `size_limit` for oversized singletons, member count, aggregate bytes,
depth, value count or number conversion. Correct the request before trying again.
Runtime observation, execution, retained-byte and deadline budgets apply
independently and remain unchanged. This pure leaf prepares data without sending
requests, scheduling work or activating any consumer. Count-based Chunk retains
its separate semantics.

## Locate rows that cannot be sent

Use `batch_fit` before submitting a request. It reports every member that
exceeds the cap even in an array by itself, in original zero-based order.
`required_bytes` includes the brackets. It is the minimum cap for that row,
not the number of additional bytes needed.

```python
from plaina.json_byte_batches import batch_fit, batch_by_bytes

rows = ["ok", "éé", "\x00", 1]
assert batch_fit(rows, 6) == [
    {"position": 1, "required_bytes": 8},
    {"position": 2, "required_bytes": 10},
]
assert batch_fit(rows, 10) == []
assert batch_by_bytes(rows, 10) == [["ok"], ["éé"], ["\x00"], [1]]
```

The six-byte review succeeds, but the builder still raises `size_limit`.
Neither operation drops, splits or truncates a row. Both validate the entire
request before reporting anything. Invalid bounds, invalid members and aggregate
limit failures are errors, not rows. The review checks its complete tagged output
and, before reporting success with no problems, the builder's complete result.
An empty input fits and produces no batches to select.

Publish `batch_fit_definition(code)` from the same captured module as the
builder. Connect the same decoded manifest and cap to `input` and `max_bytes`
on both nodes. The pure review has two tagged JSON outputs: `value` is the
problem list and `fits` is a boolean. Gate the consumer's **action** on current
`fits` equal to `true`. Supply its data from Byte batches → Select, not the
review. For example, Select path `[2]` at ten bytes yields `["\u0000"]`.

Run the review to retain the original cap, input revisions and Sources. Correct
the manifest or, if the provider allows it, change the cap Text from `6` to
`10` with a separate revision-checked `state.compare_set`. Preview `fits`,
then deliberately run the gated composition. Reopen and use `/api/read` on
the original review's `execution_output` alongside `/api/evaluate` on the
current `fits` port. Neither read invokes the consumer. See the installed-wheel
[host scenario](../tests/test_manifest_batch_fit.py) for the capture and wiring.

## Publish and compose

Use the public Runtime commands and real FileStore captures described in
[graph execution](runtime.md). Read the actual installed
`plaina.json_byte_batches` module bytes, create an immutable File with
`file.create`, and capture it with `source.capture`. Supply a Code record with
that capture as `source`, its byte SHA-256 as `sha256`, and the installed wheel's
non-null `runtime.describe()["artifact_sha256"]`. Pass the record to
`byte_batches_definition(code)` and publish its returned body through
`definition.put`. The factory selects `execute_batch`; publication checks the
source and artifact identities.

The ordinary declaration has empty object state, no defaults, pure behavior and
`effects=[]`. Its required single value ports `input` and `max_bytes`, and output
`value`, all use generic `{"kind":"json","value":...}` envelopes. Its single
`run` action accepts null. Decode JSON outputs can connect directly to either
input. `execute_batch(context, inputs)` consumes resolved Observations through
the ordinary leaf ABI.

Publish Text through `plaina.definitions.text_definition`, and Decode JSON and
Encode JSON through `plaina.node_library.node_definition(code, operation)` using
`decode_json` and `encode_json`. Capture each module's installed bytes for its
Code record. Place and connect with `graph.edit`:

```text
Text '[1,22,333]' -> Decode JSON -> Byte batches -> Encode JSON
Text '6'         -> Decode JSON -> max_bytes
```

`runtime.evaluate({"node": batch_node, "port": "value"})` previews tagged JSON
`[[1,22],[333]]`. Encode JSON previews tagged text with exact contents
`[[1,22],[333]]`. Construction, publication, wiring, Text editing and current
reads create no executions or downstream effects. An effectful consumer connected
after Encode JSON remains inactive.

## Retain, correct and reopen

Submit a deliberate occurrence with a fresh caller-owned command ID:

```python
args = {
    "target": {"node": batch_node, "port": "run"},
    "expected_definition": batch_definition_revision,
    "inputs": {}, "parent": None,
}
request = {"id": "original-batches", "op": "execution.submit", "args": args}
receipt = runtime.invoke(request)
assert receipt["error"] is None, receipt
execution = receipt["refs"]["execution"]
assert runtime.inspect(execution)["body"]["status"] == "succeeded"
saved = runtime.read({"kind": "execution_output", "execution": execution, "port": "value"})
```

The execution retains consumed input Observations, Text state revisions,
definition revisions and a closure containing the accepted topology and code
pins. Its output preserves the prepared batches. Local command acceptance alone
does not prove success; inspect the occurrence's status, error and outputs.

Edit the same upstream Text with `state.compare_set`, its current
`state_revision`, and replacement state `{"text": "[1,22,\"abc\"]"}`. At six
bytes the later `["abc"]` singleton is too large. Submit the same arguments with
a fresh ID such as `failed-batches`. This well-tagged request retains a failed
occurrence with `size_limit` and null outputs; reading its output returns
`execution_unsuccessful`. Missing or wrongly tagged ports instead refuse before
admission. Correct that Text to `[1,22,444]` and submit `corrected-batches` to
retain `[[1,22],[444]]` with the new consumed state revision. Earlier success
and failure evidence remain intact. Neither preview nor batching activates the
connected effectful consumer.

Close and reopen the same SQLite workspace with `open_workspace`. Inspect all
three occurrences and their closures; read successful outputs and the failed
output refusal. Replaying each original command ID and unchanged arguments
returns its original receipt without evaluating current inputs or loading leaf
source. Conflicting reuse returns `command_conflict`. Use a fresh ID to capture
current values deliberately.

The installed-wheel scenarios and literal boundary checks live in
[test_json_byte_batches.py](../tests/test_json_byte_batches.py). With an isolated
candidate wheel installed as described in [development](development.md), run
`python -m pytest tests/test_json_byte_batches.py -q`. These tests require the
installed leaf bytes to equal the candidate source and exercise actual FileStore
captures, Runtime commands and SQLite close/reopen.
