# Insert a new JSON member

Use `plaina.json_insert.insert_member(document, path, key, value)` to add one
absent optional member to an existing object and return the complete detached
request. This is a pure transformation of supplied data; it does not submit the
request, edit another node, or create missing parents.

```python
from plaina.json_insert import insert_member

document = {"request": {"prompt": "draft"}, "meta": {"keep": [None, False, 0]}}
result = insert_member(document, ["request"], "temperature", 0)
assert result == {"request": {"prompt": "draft", "temperature": 0},
                  "meta": {"keep": [None, False, 0]}}
assert document == {"request": {"prompt": "draft"}, "meta": {"keep": [None, False, 0]}}
assert insert_member({"rows": [{}]}, ["rows", 0], "", None) == {"rows": [{"": None}]}
```

## Inputs and limits

`path` must be a built-in list of at most 32 segments. Each segment is a built-in
strict-Unicode string selecting an existing object key, or a nonnegative built-in
integer of at most 256 bits selecting an existing array index. An empty path
selects the root, which must be an object. Numeric strings do not select array
indices. Booleans, integral floats, subclasses and implicit conversions are refused.

`key` must be a built-in strict-Unicode string. Empty, dotted, slash-containing
and `__proto__` keys are literal; there is no expression or path parser. Every
selected intermediate must exist, and the target must be an object. An existing
member always conflicts, including null or a value identical to the proposed
member. Insert never overwrites, creates parents or appends array elements.
Use existing Update for replacement and ordinary object construction for a new
object.

Before traversal, the helper validates and detaches the complete combined
`{"document": document, "path": path, "key": key, "value": value}` through public
serialization with `Limits(max_bytes=65536, max_depth=16, max_values=16384)`.
Unselected document fields and the proposed member are checked even if the target
is empty or the key collides. All limits are inclusive; keys and envelope values
count toward value occurrences, and envelope containers count toward depth.
The complete assembled **tagged** result `{"kind":"json","value": result}`
must fit the same limits. Inserting a separately valid member into a nested
object can exceed the assembled depth. Result byte/value overhead is smaller
than the combined request; result boundary fixtures can already exceed admission.
Runtime's existing Observation, evaluation and retention budgets remain unchanged.

Only built-in JSON types, finite numbers and strict Unicode are accepted.
Cycles, unsupported objects, subclasses, nonfinite numbers and unpaired surrogates
are refused. Excess selectors, resource use and decimal integer conversion are
refused. A refusal returns no partial result and never changes caller data.
Callers must not mutate operands during a call.

The direct helper retains existing object key order and appends the new key.
Untouched arrays, scalar types, finite numbers and floating-zero signs are
preserved. Shared input containers become independent result containers. Editing
any input or result cannot change a previous result. Runtime normalizes object
order; the graph makes no object-order or original JSON spelling promise.

| Error | Meaning |
| --- | --- |
| `invalid_command` | Unsupported JSON data, malformed path or key type. |
| `invalid_selection` | Missing intermediate, wrong container/index or non-object target. |
| `conflict` | The target already contains the key. |
| `invalid_utf8` | Invalid strict Unicode. |
| `size_limit` | Resource, selector or number-conversion excess. |

Helper errors use fixed payload-free messages and empty `refs`/`evidence`.
Supplied request text, path segments and keys do not appear in errors.

## Ordinary retained node

`insert_definition(code)` validates and detaches a public Code record, selects
`execute_insert`, and returns an ordinary Python leaf declaration. Code has
`source`, `sha256`, `artifact_sha256` and `entrypoint`; the factory replaces only
the entrypoint. Construction performs no I/O or publication. The declaration has
empty object state, no defaults, `behavior: "pure"` and `effects: []`.

All ports have cardinality `one`:

| Port | Direction/mode | Envelope |
| --- | --- | --- |
| `input` | in/value, required | `{"kind":"json","value": document}` |
| `path` | in/value, required | `{"kind":"json","value":["request"]}` |
| `key` | in/value, required | `{"kind":"text","value":"temperature"}` |
| `member` | in/value, required | `{"kind":"json","value":0}` |
| `run` | in/action | Null-schema explicit occurrence action. |
| `value` | out/value | `{"kind":"json","value": complete_revised_document}` |

Generic JSON envelopes require exactly `kind` and `value`, with `kind` constant
`json` and payload schema `{}`. `key` matches the existing Text shape. `path`
matches Update/Select: its payload schema is `{"type":"array","items":{"oneOf":
[{"type":"string"},{"type":"integer","minimum":0}]}}`. Use a tagged path setting
or a producer declared with that schema; a generic JSON producer cannot bind to
a narrower path port merely because its current value fits.

`execute_insert(context, inputs)` accepts Runtime Observations, for example
`inputs["key"] == {"value":{"kind":"text","value":"temperature"},"sources":[...]}`.
It returns `{"value":{"kind":"json","value": complete_revised_document}}`.
Runtime owns provenance, definition/state revisions, retained source captures,
artifact identity and explicit occurrence retention.

## Compose, retain and recover

Install the candidate wheel in an isolated target. Capture the actual installed
`plaina.text`, `plaina.node_library` and `plaina.json_insert` sources with real
FileStore `file.reference`/`source.capture` commands. Use Runtime's artifact hash
and each capture's source digest to publish declarations through `definition.put`.
Publish Text with `text_definition(code)`, Decode/Encode with
`node_library.node_definition(code, "decode_json"/"encode_json")`, and Insert
with `insert_definition(code)`. These use the existing public retained leaf ABI;
no additional store or runner is needed. See [Runtime](runtime.md) and
[Files](files.md) for source publication and graph command details.

Compose editable Text -> Decode JSON -> Insert -> Encode JSON. Set Insert's
`path` to the tagged `["request"]`, wire a second Text's `value` to `key`, and
wire an ordinary state-bearing generic JSON producer to `member`. With the
example document, key `temperature` and member `0`, preview returns the complete
request above. Publication, wiring, preview and upstream state edits create no
occurrences and do not activate connected effectful sinks.

Submit Insert's `run` explicitly with `execution.submit`, a fresh command ID,
empty overrides, `parent: null` and its expected definition revision. Inspect the
execution status: an accepted receipt alone does not prove success. A successful
occurrence retains the exact document/path/key/member Observations, their state
and definition revisions, retained code captures and artifact identity. Read the
saved `value` through `execution_output` without reevaluation.

Edit the upstream Text key and JSON member producer using revision-checked
`state.compare_set`. Fresh preview and a new explicit run consume the changed
values. Earlier outputs and evidence remain exact through workspace close/reopen.
Replay the identical original command to retrieve its identical receipt without
reevaluation or another occurrence. Changed arguments under that ID conflict.

A collision or wrong target can be a locally accepted occurrence that records
`status: "failed"`, `outputs: null` and a payload-free error. `execution_output`
refuses that history with `execution_unsuccessful`. After reopening the workspace,
correct the key or path explicitly (edit its upstream state/setting, or supply
typed overrides) and submit a **fresh ID**. Preserve the original failure; replaying
its command does not retry it. There is no automatic fallback or partial output.
Malformed pre-admission envelopes are rejected without an occurrence. Missing
ports, incompatible tags, invalid Unicode and malformed selectors can be refused
by Runtime before the helper executes, with Runtime's sanitized errors. Runtime's
schema admits integral floats as integers; the helper still refuses float selectors.

## Verification

`tests/test_json_insert.py` builds and installs the candidate in task-owned scratch
directories and compares installed module bytes to the checkout. Run the suite
with an independently installed candidate on `PYTHONPATH`, using the configured
interpreter (never install into the shared dependency environment):

```powershell
C:/wt/.venvs/f6b544f6baafc7423dd9/Scripts/python.exe -B -m pytest tests/test_json_insert.py tests/test_serialization.py -q -p no:cacheprovider
```

The tests exercise real source captures, definition publication, editable graphs,
retention, close/reopen, replay and explicit failure recovery. They retain the
existing installed-package qualification boundary; source-only execution does
not satisfy these checks.
