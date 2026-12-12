# Remove literal JSON fields

`plaina.json_omit.omit_fields(value, keys)` removes explicitly named top-level
members and preserves the complete remaining request, including unfamiliar fields.
It transforms supplied data; it does not change governing workspace state.

```python
from plaina.json_omit import omit_fields

request = {"prompt": "Review", "transient": {"attempt": 3},
           "options": {"temperature": -0.0}, "ready": False}
assert omit_fields(request, ["transient"]) == {
    "prompt": "Review", "options": {"temperature": -0.0}, "ready": False}
```

An empty selection is a validated, detached no-op. Selecting every member returns
`{}`. Every selected name must exist and occur only once in the selection; a later
missing or duplicate name rejects the whole request with `invalid_selection`.
Present `null` is removable; a missing member is not `null`.

Names are literal strict-Unicode strings: `""`, `"a.b"`, `"a/b"`, `"__proto__"` and
Unicode names have no special interpretation. Removing `"a.b"` leaves
`{"a":{"b":1}}` untouched. There is no recursive removal, path interpretation,
case folding or Unicode normalization. This is neither redaction nor authentication.
The helper preserves surviving member order; Runtime object order is not promised.
Integers, floats, booleans, nulls and signed floating-point zeros retain their types.
Nested caller/result containers and aliases are detached.

## Envelopes and limits

`omission_definition(code)` declares required single value inputs `input` and
`keys`, and output `value`, each with the existing generic tagged JSON schema:
`{"kind":"json","value":...}`. Input payloads must be a built-in object of at
most 1024 members and a built-in list of at most 1024 unique built-in strings.
The leaf validates payload shape at consumption, without changing compatibility
with existing generic JSON producers. The single `run` action has a null schema.
The declaration has no defaults, empty object state, pure behavior and `effects=[]`.
Construction detaches Code/declarations, selects `execute_omit`, and performs no
reads, registration or evaluation.

Before removing anything, the complete combined `{"input":value,"keys":keys}`
is validated and detached using public `Limits(max_bytes=65536, max_depth=16,
max_values=16384)`. All budgets are inclusive and include wrappers, punctuation,
keys and data that will be removed. The complete tagged result must fit the same
budgets; an input can fit while its tagged output exceeds the byte budget.
Runtime's existing observation, command and retained-output limits still apply.

Errors contain a fixed payload-free message. `invalid_command` covers unsupported
types, subclasses, cycles and nonfinite numbers; `invalid_utf8` covers invalid
Unicode; `size_limit` covers member/key counts, bytes, depth, value occurrences and
integer conversion excess. Nothing returns a partial result. Runtime may reject
invalid inputs before the leaf is called; this does not weaken either boundary.

## Compose, retain and correct a request

Publish the installed `json_omit.py` source as an immutable File with `file.create`,
then `source.capture`. Pass its Code record (capture, SHA-256 digest, installed
artifact identity and entrypoint) to `omission_definition`, then use ordinary
`definition.put` and `graph.edit` commands to place and connect the nodes. Runtime
verifies source and artifact pins when accepting definitions. Existing Decode JSON,
Select and Encode JSON use `plaina.node_library.node_definition` and retained source
from that installed module; Text uses `plaina.definitions.text_definition` with
retained `plaina.text` source. See [runtime](runtime.md) and [files](files.md).

Connect editable Text holding the JSON literal above to Decode JSON, then its
`value` to Omit's `input`. Connect an independently editable ordinary JSON producer
holding `["transient"]` to Omit's `keys`. Connect Omit's `value` to Select's `input`
and Encode JSON's `input`, and provide Select's `path` as `["prompt"]` using its
existing path schema. Preview shows the complete remaining request and selected
`"Review"`. Adding `"future":{"items":[1,null]}` upstream preserves that entire
field without editing a keep list. Changing the omission list to
`["transient","options"]` additionally removes `options`.

Construction, wiring, revision-checked `state.compare_set` edits and successful or
refused previews submit no occurrences. A connected explicit sink remains inactive.
Submit Omit's `run` through `execution.submit` with a fresh command ID and the
expected definition revision to deliberately retain one result. Inspect the
execution's actual status: an accepted receipt alone does not mean transformation
success. A succeeded occurrence retains the output, captured Code identity and
ordered consumed Observations with actual state/definition/source revisions.
Consumers are not automatically played.

Read a saved result with `{"kind":"execution_output","execution":ref,"port":"value"}`.
Closing and reopening the workspace preserves the original output and consumed
evidence after later producer or selector edits. Reading saved output and replaying
the original accepted command ID do not reevaluate upstream nodes or perform sink
effects. Reusing that ID for different arguments returns `command_conflict`.

Missing or wrong tagged inputs are refused before admission. Admissible malformed
payloads, unknown/duplicate selections and leaf-budget violations can instead be
locally accepted executions with `status="failed"`, `outputs=null` and retained
failure/input evidence. For example `["transient","absent"]` fails on the original
request. Correct the same producer through revision-checked `state.compare_set`
(add `"absent":null`, or remove that name from the omission list), preview the
correction and submit a fresh command ID. The new explicit result is independent;
the earlier failure remains readable after reopen.

`tests/test_json_omit.py` exercises this workflow against an isolated installed
candidate wheel, independently compares installed source bytes, and checks real
FileStore captures, SQLite preimages, saved evidence and inactive scratch-sink bytes.
