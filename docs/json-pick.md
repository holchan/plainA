# Select an exact object field set

`plaina.json_pick` builds a bounded request or report object from supplied literal
field names. It preserves the selected values, including nested contents, without
changing the original object.

```python
from plaina.json_pick import pick_fields

value = {"prompt": "Review notes", "private": "omit",
         "options": {"temperature": -0.0}, "ready": False}
assert pick_fields(value, ["options", "prompt"]) == {
    "options": {"temperature": -0.0}, "prompt": "Review notes"}
assert pick_fields(value, []) == {}
```

## Literal names and bounds

`pick_fields(value, keys)` requires a built-in object (`dict`) and a built-in
list of at most 1024 unique built-in strict-Unicode strings. Each name selects
one existing top-level field. Empty names, dots, slashes, `__proto__` and numeric
strings are ordinary literal names. `"a.b"` selects that exact key;
it does not traverse `{"a":{"b":...}}`. Names are not normalized or renamed.
Present null is selectable; missing fields never become null. A missing or
duplicate name, including one after otherwise valid names, fails the whole
selection with `invalid_selection`. No partial object is returned.

The direct helper preserves supplied key order. Runtime may canonicalize object
order; callers must not rely on Runtime object ordering. Scalar types and values
survive, including false, integer zero, floating `1.0` and negative floating zero.
Nested values are detached from the original and from each other when aliased.
Reference-shaped JSON remains opaque data; nothing is dereferenced or published.

Before selection, the complete combined `{"input": value, "keys": keys}` is
validated and detached using public `Limits(max_bytes=65536, max_depth=16,
max_values=16384)`. Every unselected field must be valid, even for `keys=[]`.
The complete result envelope `{"kind":"json","value": selected_object}` is
validated under the same limits. UTF-8 bytes, wrapper fields, container levels
and value occurrences (including object keys) count. Bounds are inclusive; one
over fails. Runtime's existing observation/execution budgets also apply unchanged.

Failures are fixed payload-free `ApiError` records with message
`Literal JSON field selection rejected the request` and empty `refs`/`evidence`:

| Code | Meaning |
| --- | --- |
| `invalid_command` | Wrong operand shapes/types, subclasses, unsupported JSON, cycles or nonfinite numbers |
| `invalid_utf8` | Invalid Unicode, including any unselected field or key |
| `size_limit` | Key count, combined bytes/depth/value occurrences, integer conversion or tagged result excess |
| `invalid_selection` | Duplicate or missing requested field |

An empty selection yields `{}` only after complete request validation. There
are no defaults, implicit enumeration, nested traversal or original-field removal.

## Capture and compose an ordinary node

Retain the actual installed module source through `file.create` (UTF-8) and
`source.capture`. Construct the ordinary Code record from the capture reference,
the source's SHA256 and the installed host's non-null
`describe()['artifact_sha256']`. `pick_definition(code)` detaches Code and selects
`execute_pick`; constructing it performs no Runtime work. Publish the definition
using `definition.put`, then place and wire it through `graph.edit`.
See [Runtime](runtime.md), [files](files.md) and [node library](node-library.md).

Pick declares these ports:

| Port | Direction/mode | Value |
| --- | --- | --- |
| `input` | Required one value input | `{"kind":"json","value": object}` |
| `keys` | Required one value input | `{"kind":"json","value": ["options","prompt"]}` |
| `value` | One value output | `{"kind":"json","value": selected_object}` |
| `run` | One action input | Null schema |

By default all three value ports use the generic tagged-JSON schema with an
unrestricted payload; object/list shapes are checked when consumed. Existing Decode
JSON and Select connect under unchanged schema equality. The retained leaf
`execute_pick(context, inputs)` receives ordinary Observations
`{"value": envelope, "sources": [...]}` and returns `{"value": result_envelope}`.
The definition is pure with `effects=[]`, empty defaults and empty state.

Compose editable Text containing this exact document into Decode JSON, then Pick:

```json
{"prompt":"Review notes","private":"omit","options":{"temperature":-0.0},"ready":false}
```

Supply Pick's `keys` from an ordinary state-bearing generic JSON producer with
state `{"keys":["options","prompt"]}` and tagged JSON output. Connect Pick's
`value` to Select with path `["prompt"]` and, independently, to Encode JSON.
Select yields tagged JSON `"Review notes"`. Encode JSON yields text:

```json
{"options":{"temperature":-0.0},"prompt":"Review notes"}
```

This creates an explicit request shape: only the supplied fields enter the
request object, and selected nested options remain complete. The supplied list
can change at runtime; an authored Object/Merge arrangement is not required.

Construction, publication, placement, wiring, state edits and repeated `evaluate`
previews create no occurrences and activate no connected consumers. A value wire
to a sink makes its value available; only an explicit sink action sends it.

## Consume a typed operation result

To pass selected evidence to the next report step, copy the producer's complete
published `evidence` port type, not its unwrapped payload schema:

```python
result_type = next(port["type"] for port in operation_definition["ports"]
                   if port["id"] == "evidence")
pick = pick_definition(code, input_type=result_type)
```

`input_type` is optional and independent of `output_type`. Both accept a complete
closed tagged JSON schema requiring exactly `kind` and `value`, with `kind` fixed
to `{"const":"json"}`. Construction validates and detaches each schema, retaining
`$defs` and local references. Supplying `input_type` changes only `input`; `keys`
and, unless pinned separately, `value` stay generic. Omitting both keeps the
original declaration. Wrong envelopes and unresolved references are refused.
Runtime's conservative exact-schema wire checks remain authoritative.

Inside an ordinary composition:

1. Connect `provider.evidence` to `pick.input` with `read: "result"` and set
   Pick's `keys` to `{"kind":"json","value":["dispatch","native"]}`.
2. Connect `pick.value` to Encode JSON's `input` with `read: "current"`. Route
   the composition entry action to `provider.run`, then `provider.$succeeded`
   to Encode JSON's `run`. Expose `pick.value` as a generic JSON output using
   `current`, and optionally Encode JSON's `value` using `result`.
3. Submit the composition once. The saved selection has exactly `dispatch` and
   `native`, for example `dispatch: "observed"`, `native.status: "accepted"`
   and `native.handle: {"job":"J7"}`. Local success is not native completion.
   A request containing `private-note` stays in the original saved evidence,
   but `request` is absent from this selection. Source references survive.

Selection is not redaction inside selected fields: all of `native` is retained.
It is independent of formatting and status routing. Reading, editing and
previewing do not invoke a provider. Previewing this result wire outside its
invocation frame refuses `activation_required`, even after an earlier run.

After reopening, read the composition's saved JSON output using
`execution_output` over `/api/read`; this requires neither the original request
nor a provider binding. To correct missing or duplicate keys without invoking
again, use a [Saved JSON output](saved-outputs.md) node pinned with
`value_schema=result_type`, selecting the earlier provider execution's `evidence`.
Wire its `value` to the typed Pick, change `keys`, and submit a fresh command ID.
Earlier failures and original evidence remain unchanged. A pinned `output_type`
mismatch fails `invalid_result` before a downstream writer runs. Do not resubmit
an uncertain provider dispatch: inspect and reconcile the original effect first.

## Wire selected fields to an operation

Use the consumer's **complete port type**, not its unwrapped payload schema.
For example, given the published [immediate report](external-workflow.md)
definition reference and retained Pick Code record:

```python
from plaina.json_pick import pick_definition

report = runtime.inspect(report_ref)["body"]
preconditions = next(port["type"] for port in report["ports"]
                     if port["id"] == "preconditions")
pick = pick_definition(code, output_type=preconditions)
```

`output_type` must declare a closed object requiring exactly `kind` and `value`,
with `kind` fixed to `{"const":"json"}`. Pick checks the schema and copies it
including `$defs` and local `$ref` paths. It changes only the output declaration;
the generic inputs and whole-request limits stay the same. Runtime checks the
actual selection against the declared type before handing it to a consumer.

1. Capture a manifest with `source.capture`. Set the [retained Text](capture-nodes.md)
   node's `capture` input to the tagged capture reference. Wire its `value` to
   Decode JSON's `input`, then Decode JSON's `value` to Pick's `input`.
2. Set Pick's `keys` to `{"kind":"json","value":["approved"]}`. Connect
   Pick's `value` to the immediate operation's `preconditions` with a `current`
   wire. Supply `in.manifest` separately, for example
   `{"kind":"json","value":{"message":"Quarterly report","values":[7,4]}}`.
3. Preview Pick or explicitly submit the report's `run`. A missing `approved`
   fails selection (`invalid_selection`); `false` fails the published constraint
   (`invalid_result`). Either rejects the report before invocation. Editing the
   original file alone does not replace a capture.
4. Correct the manifest to `{"approved":true,"notes":"draft"}`, capture it
   again and use a revision-checked `graph.edit` settings change to select the
   new capture. Preview returns only `{"approved":true}`. Submit the report with
   a fresh command ID. The provider still checks authority and revision at use;
   the projection is not permission. The example returns a total of `11`.

After reopening, use `command_receipt` with the workspace ID and original
command ID to recover a refusal or an accepted execution reference. For the
accepted report, POST `{"kind":"execution_output","execution":execution_ref,
"port":"evidence"}` to `/api/read` with the actual reference. Inspect the
execution's `inputs.preconditions.sources` for the original capture and definition
revisions. Reading evidence does not dispatch work. Check `dispatch` and
`native.status` separately from local acceptance; reconcile unknown effects
with the provider instead of submitting again.

## Retain, read, reopen and correct

Submit `execution.submit` to Pick's `run` with a fresh command ID, its current
`expected_definition` revision, `inputs: {}` and `parent: null`. Inspect the
receipt's execution reference: successful work records `status: "succeeded"`,
the exact output and consumed `input`/`keys` Observations with ordered state and
definition provenance. Definitions retain their actual code-source captures.
Only the deliberately submitted occurrence runs; attached consumers remain idle.
Read the saved output with:

```python
{"kind": "execution_output", "execution": execution_ref, "port": "value"}
```

Edit the Text or key producer using public `state.compare_set` with the instance,
its current `expected_revision`, and the complete replacement state. For example,
`{"keys":["ready","prompt"]}` selects a different field set. A fresh preview
and a fresh explicit command consume the new state. Original outputs and consumed
evidence remain unchanged through actual workspace close/reopen. Saved reads and
replay of the original accepted command do no transformation evaluation and
produce no new occurrence or sink effect. Reusing its command ID with different
arguments fails `command_conflict`.

Missing inputs and wrong tags are rejected before admission. Admissible tagged
payloads with wrong object/list shapes, duplicate/missing keys or transformation
budget excess are accepted as work, then recorded `failed` with null outputs and
their consumed evidence. Runtime's stricter admission limits can reject earlier.
Correct the producer state or submitted values and use a **fresh command ID**;
the failed evidence survives correction and reopen. Source-digest and installed
artifact mismatches remain Runtime refusals.

## Verification

`tests/test_json_pick.py` uses literal independent expected objects, scalar type
and sign oracles, real FileStore captures, independently read complete SQLite
preimages, retained code/state revisions, close/reopen and a connected filesystem
sink. Its session fixture builds a wheel in a task-owned temporary copy, installs
only into an isolated target, probes through `PYTHONPATH`, requires artifact
identity and compares installed module bytes to checkout candidate bytes.

Build/install the candidate into a dedicated temporary target as described in
[development](development.md); set `PYTHONPATH` to that installed target. The
suite refuses source-tree imports. Run from the checkout:

```powershell
python -B -m pytest tests/test_precondition_projection.py::test_pick_only_declared_preconditions_from_manifest -q -p no:cacheprovider
python -B -m pytest tests/test_workflow_result_fields.py -q -p no:cacheprovider
python -B -m pytest tests/test_json_pick.py tests/test_node_library.py tests/test_serialization.py tests/test_definitions.py -q -p no:cacheprovider
```

Existing consumers and shared Python dependencies need no changes.

The result-field suite requires the same scratch-installed candidate. Its real
loopback/SQLite scenarios check out-of-frame refusal, one counted deterministic
provider invocation, complete saved Observations and definition revisions,
reopen/readback with one HTTP read and no command, correction from saved evidence,
and output mismatch before a filesystem writer. These are local provider-contract
checks, not live remote-provider or native-host conformance.
