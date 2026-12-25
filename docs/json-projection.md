# JSON record projection

`plaina.json_projection.project_values(values, path)` selects one literal nested
path independently from every supplied JSON value. It returns one detached list
in input order, preserving duplicates, nulls, selected nested arrays/objects,
integer versus float types and floating zero signs.

```python
from plaina.json_projection import project_values, project_values_or

assert project_values([
    {"profile": {"name": "Ada"}},
    {"profile": {"name": None}},
    {"profile": {"name": "Ada"}},
], ["profile", "name"]) == ["Ada", None, "Ada"]
assert project_values([[0, False], ["x", None]], [1]) == [False, None]
assert project_values_or([
    {"profile": {"name": "Ada"}},
    {"profile": {"name": None}},
    {},
    {"profile": {"name": False}},
    {"profile": {"name": "Ada"}},
], ["profile", "name"], "(missing)") == ["Ada", None, "(missing)", False, "Ada"]
```

`values` must be a built-in list of 0–1024 built-in JSON values. `path` must be a
built-in list of 0–32 built-in strict-Unicode strings or nonnegative integers;
booleans and subclasses are refused. Strings select exact object keys; integers
select exact array indices. `""`, `"0"`, `"__proto__"`, `"a/b"` and `"a.b"` are literal
keys. There is no trimming, normalization, coercion, dot/slash interpretation,
flattening, reference dereferencing, skipped record or default. Present null is
successful; any missing key, out-of-range index or wrong container fails the
whole projection. Empty path copies the entire input list. Empty input returns
`[]` only after validating the entire path.

Before traversal, the complete combined `{"values": values, "path": path}` request
is validated and detached through public strict serialization with inclusive
`Limits(max_bytes=65536, max_depth=16, max_values=16384)`. Unselected fields and
later rows count too. Keys count as values; the request wrapper contributes to
nesting, value and byte budgets. The complete selected list is validated with
the same limits and the ordinary Runtime Observation contract. Runtime's
existing observation and cumulative execution limits also apply. Projection
cannot expand a validated input into a larger JSON list, but retained provenance
and enclosing executions still consume Runtime budgets.

Malformed types/paths, nonfinite numbers, unsupported or cyclic containers yield
payload-free `ApiError("invalid_command", ...)`; failed member selection yields
`invalid_selection`, invalid Unicode yields `invalid_utf8`, and count, depth,
value, byte or numeric-conversion excess yields `size_limit`. A refusal returns
no partial list or fallback null and does not mutate inputs or earlier results.

## Ordinary node ports

`projection_definition(code)` returns a detached definition with pure behavior,
`effects=[]`, empty object state and no defaults. It copies the supplied Code
record and changes only its entrypoint to `execute_project`. Construction does
not read source, register a feature or evaluate anything. Publish actual module
source through FileStore, then `definition.put` validates its digest and installed
artifact identity. `execute_project(context, inputs)` uses the standard retained
leaf ABI for both value preview and explicit execution.

| Port | Direction/mode | Cardinality | Value |
| --- | --- | --- | --- |
| `input` | in/value | one, required | Generic tagged JSON; payload must be a list at consumption |
| `path` | in/value | one, required | Tagged JSON array of literal strings/nonnegative integers |
| `run` | in/action | one | Null occurrence |
| `value` | out/value | one | Generic tagged JSON containing the selected list |

The generic JSON schemas match the existing Decode JSON, Select and Encode JSON
ports structurally. The path schema matches Select's existing path schema.
A generic decoded JSON output can bind directly to `input`. For `path`, supply
`{"kind":"json","value":["profile","name"]}` as a setting or use an explicitly
path-typed producer. A general JSON output requires its declared schema to be
specialized to that path schema before it can be wired to `path`.

## Optional report columns

`project_values_or(values, path, fallback)` maps the same literal path over a
heterogeneous supplied list. Each absent selection uses the caller's explicit
fallback. Missing keys, out-of-range indices and wrong intermediate containers
are absent; present null, false, zero, empty strings and empty containers retain
their own values. The example above produces exactly
`["Ada",null,"(missing)",false,"Ada"]`, with one result per record in original
order. Empty path copies each original member; an empty list returns `[]` only
after validating the path and fallback. Reference-shaped objects remain opaque.

The complete combined `{"values": values, "path": path, "fallback": fallback}`
request uses the same inclusive serialization limits and 1024-row/32-segment
bounds as strict projection. Every row member and the entire fallback are
validated, including unused data. The fallback must be one complete built-in
JSON value. The complete tagged output `{"kind":"json","value":[...]}` is
independently bounded by the same serialization limits. Repeating a large valid
fallback may exceed byte, depth or value budgets: this returns sanitized
`size_limit` with no partial list. Runtime Observation and cumulative execution
budgets still apply. Malformed data, Unicode and resource refusals use the error
codes described above. Returned containers share no mutable state with inputs
or with other rows, including repeated fallback containers. Strict
`project_values` continues to fail missing selections with `invalid_selection`.

`projection_or_definition(code)` declares the pure optional-column leaf and
detaches the supplied Code, setting its entrypoint to `execute_project_or`.
Publication checks actual retained module bytes and installed artifact pins
through the same FileStore and `definition.put` commands. State/defaults remain
empty and effects are `[]`.

| Port | Direction/mode | Cardinality | Value |
| --- | --- | --- | --- |
| `input` | in/value | one, required | Generic tagged JSON; payload must be a list at consumption |
| `path` | in/value | one, required | Generic tagged JSON; payload must be a literal path list at consumption |
| `fallback` | in/value | one, required | Generic tagged JSON containing the explicit fallback |
| `run` | in/action | one | Null occurrence |
| `value` | out/value | one | Generic tagged JSON containing the complete ordered column |

All three value inputs accept ordinary Decode JSON outputs directly. Compose
editable Text -> Decode JSON -> optional projection -> Encode JSON, with
separate Text -> Decode JSON producers connected to `path` and `fallback`.
Use the heterogeneous array above, path text `["profile","name"]` and fallback
text `"(missing)"`. Encode JSON previews `["Ada",null,"(missing)",false,"Ada"]`.
The generic schemas validate tagged JSON at admission; list/path payload families
are validated when consumed.

Publication, placement, wiring, editing and preview create no execution
occurrences or downstream file effects. Submit the optional projection's `run`
deliberately using `execution.submit`, as below. It retains exact values, path,
fallback, consumed state/definition revisions and complete output. Change the
record Text and fallback Text through `state.compare_set`, then submit a fresh
command ID: old results preserve the originals and the new run captures the
edits. Closing and reopening the workspace preserves both results and their
provenance; reading old execution outputs does not evaluate producers.

A later row that exceeds the combined input budget, or a fallback that expands
past the output budget, leaves an accepted occurrence with failed status, null
outputs and sanitized `size_limit`. Correct the producer or fallback through
ordinary public state/graph commands and submit a fresh command ID. The
corrected run can succeed while the original failed evidence survives reopen.

## Select reports that supplied a field

Use `plaina.json_projection.presence_definition(code)` when a null fallback
would hide the difference between an omitted field and an explicit null. This
pure leaf takes generic tagged JSON on `input` and `path`. Its `presence` output
is generic tagged JSON, compatible with `plaina.json_mask.mask_definition`:

```text
Saved JSON output.value -> Projection.input
Saved JSON output.value -> Mask.input
Projection.presence -> Mask.mask
```

For example, select the same saved report array on both input wires:

```json
[{"job":"A","report":{"result":null}}, {"job":"B","report":{}},
 {"job":"C","report":{"result":false}}, {"job":"D","report":{"result":0}}]
```

Set `Projection.path` to `{"kind":"json","value":["report","result"]}`.
`project_values_or` with fallback null gives `[null,null,false,0]`, while
`project_presence` gives `[true,false,true,true]`. `Mask.value` keeps the
complete rows A, C and D in order, including the original null, false and zero.
Empty strings and containers are present too. `[]` selects each row itself;
`["a.b",0]` tests index zero under the literal key `a.b`. Wrong containers,
missing keys and out-of-range indices give false. A Boolean path segment gives
`invalid_command` even with no rows; correct the path before previewing again.
The strict projection's combined request limits and optional projection's
tagged result and Runtime provenance limits apply.

To preserve the decisions, submit `Projection.run` and read its `presence`
execution output. Submit `Mask.run` separately to retain the selected rows.
Reading these saved outputs after changing the selector does not run the
producer. Presence says nothing about provider success or handle usability.

## Compose, retain and correct

Publish captured source for installed `plaina.text`, `plaina.node_library` and
`plaina.json_projection` through ordinary `file.reference`, `source.capture` and
`definition.put` commands. Use the installed host's non-null
`runtime.describe()["artifact_sha256"]` and the SHA256 of the actual source bytes.
Place editable Text, Decode JSON, projection and Encode JSON nodes with
`graph.edit`. Connect:

```text
Text.value -> Decode JSON.input
Decode JSON.value -> projection.input
projection.value -> Encode JSON.input
```

Set Text state to the literal JSON profile array shown above and projection's
`path` setting to `{"kind":"json","value":["profile","name"]}`. Previewing
`projection.value` yields `{"kind":"json","value":["Ada",null,"Ada"]}`;
Encode JSON yields `{"kind":"text","value":"[\"Ada\",null,\"Ada\"]"}`.
For a table, Text `[[0,false],["x",null]]` with path `[1]` selects `[false,null]`.

Publication, placement, wiring, editing and preview create no execution
occurrences. Retain a result deliberately using the ordinary command below;
`node` is the placed projection reference and `revision` its definition revision:

```python
capture_command = {"id": "capture-names", "op": "execution.submit", "args": {
    "target": {"node": node, "port": "run"},
    "expected_definition": revision, "inputs": {}, "parent": None}}
receipt = runtime.invoke(capture_command)
assert receipt["error"] is None  # local acceptance
execution = runtime.inspect(receipt["refs"]["execution"])["body"]
assert execution["status"] == "succeeded"  # separate transformation outcome
read_request = {"kind": "execution_output",
                "execution": receipt["refs"]["execution"], "port": "value"}
retained = runtime.read(read_request)
```

The occurrence preserves consumed input/path observations and their ordered
state/definition provenance. Close the workspace and reopen the same directory
with `open_workspace`: `runtime.read(read_request)` returns the historical output.
Replaying the identical accepted command returns its original receipt without
evaluation; changing its contents under the same ID yields `command_conflict`.
A value-connected explicit sink remains inactive. Submit the sink's own `run`
separately to authorize writing the current encoded value.

Change Text through `state.compare_set` with its current state revision. Preview
and a new explicit projection submission see the replacement; old results retain
the original values and revisions. Missing inputs, wrong tagged kinds and invalid
path schemas are refused before admission. A generic JSON scalar, bad later row
or exceeded projection budget can pass admission but leave a failed occurrence
with null outputs and a sanitized error. Inspect the occurrence status rather
than treating local acceptance as transformation success. Correct the ordinary
Text producer/path setting (or path producer state) through public commands and
submit a fresh command ID. Earlier failed evidence remains readable after reopen.

This capability transforms supplied JSON and preserves consumed provenance. It
does not parse records, invoke actions per member, refresh Files or activate
consumers. Source references remain opaque JSON values.

## Installed verification

From the checkout in PowerShell, use the assigned dependency interpreter:

```powershell
$env:PYTHONPATH = 'src'
& C:/wt/.venvs/f6b544f6baafc7423dd9/Scripts/python.exe -B tests/test_json_projection.py tests/test_json_projection.py
& C:/wt/.venvs/f6b544f6baafc7423dd9/Scripts/python.exe -B -m pytest tests/test_json_exists.py tests/test_serialization.py -q -p no:cacheprovider
```

The runner builds a candidate wheel from copied source into a task-owned temporary
directory, installs only into its temporary target, compares installed source
bytes and checks the actual artifact digest. It sets that target on `PYTHONPATH`
for `python -B -m pytest tests/test_json_projection.py -q -p no:cacheprovider`.
The second command runs focused source regressions with this checkout on
`PYTHONPATH`. Neither command installs into the shared dependency cache.
