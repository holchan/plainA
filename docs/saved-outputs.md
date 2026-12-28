# Compose a saved execution output

Use `plaina.saved_outputs.saved_output_definition(code, kind)` to read one exact
saved occurrence and output port as an ordinary node. Supported kinds are `text`,
`json`, `ref`, and `capture`. Publish a retained capture of the installed
`plaina.saved_outputs` source with its real source digest and installed artifact
identity through `definition.put`, then place and wire the returned definition.
Constructing a definition performs no registration or read.

Every reader has a required generic tagged-JSON `request` input, a one/null-schema
`run` action and a typed `value` output. State and defaults are empty; behavior is
`read` with `local_read`. The retained `execute_text`, `execute_json`, `execute_ref`
or `execute_capture` entrypoint fixes the kind independently of mutable settings.
Unsupported kinds fail with `invalid_declaration`.

The complete input envelope is:

```json
{"kind":"json","value":{"execution":{"workspace":"workspace-id","object":"execution-id"},"port":"value"}}
```

Its payload must contain exactly `execution` (a public execution Ref) and `port`
(a nonempty strict-Unicode string). Port names are literal: `run`, `Run`, spaces,
punctuation and Unicode are distinct. There is no trimming, pattern matching,
case folding, unknown-ID fallback or latest-result selection. The entire payload
is detached and bounded to 65,536 UTF-8 JSON bytes, depth 16 and 16,384 values,
including object keys. The complete returned Observation is validated, detached
and subject to serialization limits (1 MiB, depth 64, 100,000 values) and the
Runtime's cumulative evaluation/execution budgets. Overflow fails with no
truncated or empty substitute.

## Find the ports an execution saved

Publish `plaina.saved_outputs.saved_output_inventory_definition(code)` from the
same retained module. Give its `request` the execution Ref itself in tagged JSON,
not a port name or a selector:

```json
{"kind":"json","value":{"workspace":"workspace-id","object":"execution-id"}}
```

Preview `value` to inspect one local execution snapshot. The JSON payload has
`execution`, the observed execution `revision`, the captured `definition` Ref
and revision, local `status` and `dispatch`, and `ports`. Each row contains only
the literal port ID, saved Value kind and a ready-to-use selection. For example,
an operation accepted by a provider may have just this row:

```json
{"port":"evidence","kind":"json","selection":{"execution":{"workspace":"workspace-id","object":"execution-id"},"port":"evidence"}}
```

Connect `value` to Select's `input`, set its JSON `path` to
`["ports",0,"selection"]` for this row, then wire Select's `value` to the
saved JSON reader's `request`. The reader returns the original evidence,
including the saved job handle and input Sources, without a provider binding.
Choose the row and reader kind from the actual inventory: another occurrence
may also have `out.report`. Rows sort by literal ID, not declaration order.

Local `succeeded` does not mean remote completion. A successful execution can
have an empty `ports` array. `accepted`, `running`, `failed` and `interrupted`
also have no rows; check `status` and `dispatch` before deciding what to do.
The inventory never infers native status, copies payloads into rows, consults
current wiring or calls a provider. Preview again for a fresh snapshot. Explicit
`run` retains the consumed request and that snapshot's projection even if the
producer later settles. Read the inventory run's `value` with `execution_output`.

The complete inventory request observation map and each selection must fit the
65,536-byte request budget above. The snapshot and result each use the 1 MiB
serialization budget. Foreign or missing references, non-executions, malformed
records and oversized results fail the read rather than returning partial rows.

## Historical Text and JSON composition

Explicitly run a Text node to retain its current value and save the execution Ref
from the accepted receipt. An editable JSON selector node can emit the request
above and connect to a saved Text reader. Connect its `value` to Join's `parts`
and Join to `node_library`'s `encode_text` input. Selecting the first saved value
continues to produce its original text and UTF-8 octets after the Text state is
edited and another occurrence is captured. CRLF, null characters and non-BMP
Unicode remain literal text. Submit the encoder's `run` action to save those
historical octets as later explicit work; this creates only an encoder occurrence
and does not run the original Text producer, reader or Join as actions.

A saved JSON reader connects directly to `node_library`'s Select or Encode JSON.
JSON null, false, integer zero, floating-point values and negative zero retain
their types and signs. Select paths are arrays of literal keys/indexes; a key
such as `a/b.compass` is not interpreted as a path expression. See
[node library](node-library.md) for those consumers and
[runtime](runtime.md) for public command shapes.

Outputs use the public tagged Value envelopes:

| Kind | Envelope |
| --- | --- |
| Text | `{"kind":"text","value":"old\r\ncompass 🧭"}` |
| JSON | `{"kind":"json","value":{"items":[null,false,0,1.0,-0.0]}}` |
| Ref | `{"kind":"ref","value":{"workspace":"w","object":"file-id"}}` |
| Capture | `{"kind":"capture","value":{"workspace":"w","object":"capture-id"}}` |

Ref and capture readers return the saved identity without dereferencing its
target. A saved successful decision is data; reading it grants no fresh dispatch
permission and establishes no provider completion.

## Wire a saved Text report to a constrained input

The default Text reader declares any string. It cannot connect to an operation's
`in.text` port limited to 1–12 characters, even if the selected report fits.
Graph admission compares declarations, not the current value. Take the exact
input schema from the published operation definition `invoke_ref` and use the
retained `plaina.saved_outputs` code record `code`:

```python
from plaina.saved_outputs import saved_output_definition

body = runtime.inspect(invoke_ref["ref"])["body"]
schema = next(port["type"] for port in body["ports"] if port["id"] == "in.text")
reader = saved_output_definition(code, "text", value_schema=schema)
```

Publish and place `reader`. Set `request` to the tagged JSON selection above,
using the producing execution Ref and its literal `value` port. Connect the
reader's `value` to `in.text` with a `current` binding. After reopening, preview
`value`: a saved `ALPHA BETA` returns unchanged with its original Sources.
Only an explicit operation run with the matching capability submits the report.
Neither a successful preview nor a local receipt proves remote completion.

Selecting `REPORT TOO LONG` or a JSON string instead of Text fails with
`invalid_result` before dispatch. The producer does not run again. Correct the
selection and preview again; to retain a corrected reader occurrence, submit
`run` with a fresh command ID. The failed occurrence stays failed.

`value_schema` is keyword-only for Text and JSON. Supply a complete object
schema with `additionalProperties: false`, exactly the two required properties
`kind` and `value`, and a `kind` constant matching the reader (`text` or `json`).
The reader copies the supported schema intact, including local `$defs` and
`$ref`. It never infers a schema from history or converts values. Ref and
capture readers have fixed identity schemas and reject this option.

In a Text pin, each local `$ref` must name a checked subschema. For example,
`#/$defs/report~1~0` selects the definition named `report/~`. A pointer to
the `$defs` or `properties` map itself, or into literal data such as
`#/$defs/sample/const`, fails with `unsupported_schema` when you declare the
reader. A `$ref` key inside a `const` or `enum` literal remains ordinary data.

## Wire retained JSON to a typed input

The default JSON reader declares any JSON payload. For a consumer with a
narrower input, publish a reader with that input's **complete tagged Value
schema**, not just its payload schema. For example, given a published
[Inspect definition](external-nodes.md), its DefinitionRef `inspect_ref` and
the retained reader code record `code`:

```python
from plaina.saved_outputs import saved_output_definition

body = runtime.inspect(inspect_ref["ref"])["body"]
prior = next(port["type"] for port in body["ports"] if port["id"] == "prior")
reader = saved_output_definition(code, "json", value_schema=prior)
```

Publish `reader` and place it like any other definition. Set its `request` to
`{"kind": "json", "value": {"execution": original_execution_ref, "port": "evidence"}}`
or wire an editable selector that returns this Value. Connect `value` to
Inspect's `prior` with a `current` binding. The same output can feed Cancel's
`prior`. Preview the reader after reopening without a provider: it returns
the saved request, handle and status, not a live status check. To inspect
the job, reopen with the matching capability and explicitly run Inspect.
Inspect retains its own observation without changing the original evidence.

Selecting a saved scalar such as `7`
for an object input fails with `invalid_result` before dispatch. Correct the
selector to the original execution and port, then preview again.

## Evidence, capture and reopening

The reader delegates once to `Runtime.read(kind="execution_output")`, preserving
the saved value's original Sources. These can include the original state,
definitions and retained input captures. Runtime additionally attaches the
consumed selector's Sources and the reader's definition evidence. Those describe
the historical data and the new selection separately. The reader creates no
execution Source or new value digest and owns no second history store.

When downstream work is submitted, Runtime preserves original state Sources as
historical evidence rather than requiring their revisions to remain current.
State actually read during input resolution, including the editable selector,
is rechecked under the admission lock. A concurrent selector edit rejects the
pending submission with `conflict`; an edit to the historical producer does not.
The downstream occurrence retains the chosen input and its original Sources.

Previewing the reader or its value consumers creates no execution and never
evaluates the selected producer, loads its code or refreshes a live File. An
explicit reader `run` saves only the reader's own occurrence, chosen value and
consumed selector. Change the selector with `state.compare_set` and submit a
fresh reader command ID to capture a different selection. Earlier reader results
and their consumed selection stay exact. Close and reopen the workspace to read
those results independently of current code or placement. Replaying the original
accepted command returns its receipt without another saved read or execution;
different arguments under the same ID fail with `command_conflict`.

A composition binding with `read="result"` refers to a child's result inside
its containing action frame. A saved-output reader instead names an independent
historical occurrence and needs no containing action frame. See
[run history](run-history.md) for browsing retained occurrences.

## Refusals and correction

Malformed selectors fail with `invalid_selection`, invalid Unicode with
`invalid_utf8`, and budget overflow with `size_limit`. The wrong saved Value kind
fails with the fixed `invalid_result` message. Runtime preserves
`missing_reference`, `not_terminal`, `execution_unsuccessful`, `missing_port` and
native integrity/storage refusals. Neither failed nor interrupted/unknown-dispatch
producer work becomes a successful value.

Malformed tagged inputs can be refused before reader admission. An admissible
JSON request whose selection fails is accepted as reader work, then retained as
a failed occurrence with null outputs. Correct the selection, or independently
let the real producer settle, then submit a fresh reader ID. The reader never
waits, cancels, retries, reconciles or upgrades producer state. Earlier failures
survive reopening. Unknown dispatch still needs reconciliation by its actual
execution owner before a potentially duplicate effect.

## Installed verification

Build a wheel from a task-owned temporary source copy, then install with
`pip install --no-index --no-deps --target <isolated-target> <wheel>` using the
declared dependency interpreter. Set `PYTHONPATH` to that target before running:

```text
python -B -m pytest tests/test_workflow_available_ports.py tests/test_saved_outputs.py tests/test_saved_output_schema_wire.py tests/test_saved_text_schema.py tests/test_node_library.py tests/test_run_history.py tests/test_runtime.py tests/test_definitions.py -q -p no:cacheprovider
```

The saved-output suite requires a non-null artifact identity, compares installed
`saved_outputs.py` bytes independently with the candidate, and publishes actual
installed source through real FileStore commands. It has no prerequisite on
`capture_nodes` and never fabricates an artifact digest.
