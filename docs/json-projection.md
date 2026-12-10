# Project a field or column from JSON records

`plaina.json_projection` selects one literal path from every member of a supplied
JSON list. It preserves row order, duplicates, present nulls and nested selected
values. For example:

```python
from plaina.json_projection import project_values

assert project_values([
    {"profile": {"name": "Ada"}},
    {"profile": {"name": None}},
    {"profile": {"name": "Ada"}},
], ["profile", "name"]) == ["Ada", None, "Ada"]
assert project_values([[0, False], ["x", None]], [1]) == [False, None]
```

This transforms supplied JSON and preserves consumed provenance. It does not
parse records, invoke per-member actions, refresh Files or activate consumers.
Use existing Decode JSON and Encode JSON nodes for wire text. A typical editable
composition is Text → Decode JSON → projection → Encode JSON → explicit sink.
No CSV or JSON Lines adapter is required.

## Helper and ports

`project_values(values, path)` accepts a built-in list of 0–1024 built-in JSON
values and a built-in list of 0–32 path segments. Each segment must be a built-in
strict-Unicode string or nonnegative integer; booleans and subclasses are refused.
String segments select exact object keys, integer segments exact array indices.
The keys `""`, `"0"`, `"__proto__"`, `"a/b"` and `"a.b"` are literal keys. There
is no trimming, Unicode normalization, dot/slash expression syntax, coercion,
flattening, default value, row skipping or opaque-reference dereferencing.

An empty path returns a detached copy of the complete input list. An empty input
returns `[]` after validating the entire path. A missing key, out-of-range index
or wrong intermediate container in any row refuses the entire call. Present null
is successful. Integer versus float and floating zero signs survive. Inputs,
separate results and duplicate selected containers do not share mutable ownership.
Trusted callers must not mutate arguments concurrently with a call.

`projection_definition(code)` returns a detached declaration. It changes only
the supplied Code record's `entrypoint` to `execute_project`, without source
access, registration or evaluation. Publish the actual module bytes as retained
source, naming their SHA256 and the installed wheel artifact SHA256. Runtime
validates those pins at publication and uses its existing Python leaf ABI.

| Port | Direction/mode | Cardinality | Schema |
| --- | --- | --- | --- |
| `input` | in/value | one, required | Generic tagged JSON |
| `path` | in/value | one, required | Tagged JSON array of string/nonnegative integer segments |
| `run` | in/action | one | null |
| `value` | out/value | one | Generic tagged JSON |

The generic JSON schema is structurally identical to existing Select and
Decode/Encode JSON ports; the path schema matches Select. List shape and the
tighter resource limits are checked when consumed. There are no defaults,
state is an empty object, behavior is `pure`, and effects are `[]`.
`execute_project(context, inputs)` consumes ordinary Observations and returns
`{"value": {"kind": "json", "value": selected_list}}`; Runtime owns inherited
sources, retained outputs and execution evidence.

## Whole-request validation and refusal

Before selecting any row, the helper validates and detaches the complete
`{"values": values, "path": path}` request using public strict serialization
with `Limits(max_bytes=65536, max_depth=16, max_values=16384)`. These inclusive
budgets count the combined object and both lists, including keys, unselected
fields and later rows. The byte budget is compact strict UTF-8 JSON. Container
depth and value occurrences follow [serialization](serialization.md).

The complete selected list passes those same limits and is detached again.
Output alone cannot exceed the admitted combined request's size/depth/value
budgets because this operation selects subtrees without expansion. Runtime's
existing Observation/envelope, cumulative evaluation and retained-output limits
also apply unchanged. No overflow returns a truncated or partial output.

Errors are fixed payload-free `ApiError` records:

| Code | Cause |
| --- | --- |
| `invalid_command` | Malformed JSON values, types, cycles or path segments, including unsupported containers/subclasses and nonfinite numbers |
| `invalid_selection` | Any row lacks the requested key/index or has the wrong container kind |
| `invalid_utf8` | Invalid Unicode in any field, key or segment |
| `size_limit` | Row/segment count, byte/depth/value budget or number-conversion excess |

An ordinary Runtime submission with missing inputs, incompatible tagged kinds
or an invalid path schema is refused **before admission**, creating no execution.
A schema-compatible scalar input or later missing field reaches the projection:
`execution.submit` can return a locally accepted receipt while its occurrence
has `status: "failed"`, `outputs: null` and a sanitized error. Reading that
output returns `execution_unsuccessful`. Always inspect the occurrence status;
local acceptance does not establish successful transformation.

## Capture, read, reopen and correct

After publishing and placing the definitions, wire Text `value` to decoder
`input`, decoder `value` to projection `input`, and projection `value` to encoder
`input`. Set the projection's authored settings to
`{"path": {"kind": "json", "value": ["profile", "name"]}}` through ordinary
graph commands. Set Text state to the literal profile array above using
`state.compare_set` with the currently inspected `state_revision`.

With an open public Runtime `runtime` and the placed projection's ref `node`,
preview and explicitly retain a result as follows. Persist the command and
receipt through the host's ordinary workspace workflow:

```python
preview = runtime.evaluate({"node": node, "port": "value"})
assert preview["value"] == {"kind": "json", "value": ["Ada", None, "Ada"]}
command = {
    "id": "retain-profile-names", "op": "execution.submit",
    "args": {
        "target": {"node": node, "port": "run"},
        "expected_definition": runtime.inspect(node)["body"]["definition"]["revision"],
        "inputs": {}, "parent": None,
    },
}
receipt = runtime.invoke(command)
assert receipt["error"] is None
execution = receipt["refs"]["execution"]
assert runtime.inspect(execution)["body"]["status"] == "succeeded"
read_request = {"kind": "execution_output", "execution": execution, "port": "value"}
saved = runtime.read(read_request)
assert saved["value"] == {"kind": "json", "value": ["Ada", None, "Ada"]}
```

Encoder preview produces exactly `["Ada",null,"Ada"]`. Publishing, placement,
wiring, state edits and repeated previews create zero execution occurrences and
do not write a value-connected sink. The deliberate projection `run` creates
only its own occurrence with consumed input/path Observations and actual
state/definition revisions. A later separate sink submission writes its
then-current encoded bytes; it does not implicitly use a saved projection.

Close and reopen the same workspace with `open_workspace(workspace_path)`.
`runtime.read(read_request)` returns the original saved Observation, and
`runtime.invoke(command)` returns the original receipt without projection
evaluation or a new occurrence/effect. Changing a command while reusing its ID
returns `command_conflict`. Replaying a sink's accepted command does not write
again.

To recover from a malformed later row, keep its failed receipt, correct Text
through `state.compare_set`, and/or correct the authored `path` with a
`graph.edit` settings replacement. Preview the corrected value and submit
projection `run` with a **fresh ID**. Earlier failure evidence and successful
outputs remain readable after reopen. For table columns, replace Text with
`[[0,false],["x",null]]` and path with `[1]`: the selected list is `[false,null]`.
