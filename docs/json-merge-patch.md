# Revise a nested request with JSON Merge Patch

`plaina.json_merge_patch` applies [RFC 7396](https://www.rfc-editor.org/rfc/rfc7396)
to two supplied JSON values. An object patch recursively merges members into the
document, starting with an empty object if the document is not an object. A null
object member deletes that literal key, including inside nested objects; deleting
an absent key is harmless. Arrays and every other non-object patch replace the
whole target value. A root null patch returns null.

```python
from plaina.json_merge_patch import merge_patch

document = {"options": {"seed": 7, "temperature": 0.2}, "keep": False, "obsolete": 1}
patch = {"options": {"temperature": 0}, "obsolete": None, "new": [1, 2]}
assert merge_patch(document, patch) == {
    "options": {"seed": 7, "temperature": 0}, "keep": False, "new": [1, 2]}
assert merge_patch(5, {"a": None}) == {}
assert merge_patch(5, {}) == {}
assert merge_patch({"a": 1}, None) is None
```

Empty object patches preserve objects and convert scalars or arrays to `{}`.
Null deletes only when it is an object member of the patch: nulls in replacement
arrays remain data. Merge Patch cannot set an object member to null; use a
literal-path [replacement](json-update.md) for that operation. Keys, including
empty, dotted, slashed and Unicode names, are literal. Reference-shaped objects
are ordinary JSON data: their members participate in the same merge rules, and
no reference is opened or resolved.

The separate [Overlay](json-overlay.md) stays shallow and treats null as a value.
The node library's [Merge](node-library.md) still requires disjoint object keys.
Existing-path replacement and [field omission](json-omission.md) keep their own
contracts. Merge Patch does not change any of those operations.

## Ports and bounds

`merge_patch(document, patch)` returns a detached JSON value without changing its
inputs. Untouched members retain exact supported integers, float versus integer
types, the signs of floating zeros, Unicode and array order. Runtime does not
promise original JSON spelling or object insertion order.

The complete combined `{"document":document,"patch":patch}` is validated and
detached before transformation, even for overwritten or deleted values. The
complete tagged result `{"kind":"json","value":result}` is validated again.
Both use public serialization
`Limits(max_bytes=65536, max_depth=16, max_values=16384)`, inclusively. Wrappers,
UTF-8 bytes, keys, container levels and value occurrences all count. Runtime's
independent command, observation, execution and retention budgets stay unchanged.

Subclasses, unsupported Python values, cycles and nonfinite numbers raise
payload-free `ApiError` with code `invalid_command`. Malformed Unicode returns
`invalid_utf8`; byte, depth, value or integer-conversion excess returns
`size_limit`. No partial mutation, truncated output or default result is returned.

`patch_definition(code)` constructs a detached ordinary Python leaf declaration
without I/O or execution. The caller supplies a retained Code record; Runtime
validates source capture, digest and installed artifact at publication. The
required single value inputs `document` and `patch`, and output `value`, use the
same generic `{"kind":"json","value":payload}` schema as Decode JSON, Select
and Encode JSON. The single `run` action accepts null. State is empty with no
additional properties; there are no defaults; behavior is pure with `effects: []`.

`execute_patch(context, inputs)` consumes ordinary Observations such as
`inputs['document'] = {"value":{"kind":"json","value":document},"sources":[...]}`
and returns `{"value":{"kind":"json","value":result}}`. Runtime owns retention
and progression; no new registry or execution command is needed.

## Send the complete manifest to an operation

For an operation with a strict `in.manifest` port, copy its **entire** tagged
Value type, not just the schema under `properties.value`. Given the operation's
`external_definition` body and the retained Merge Patch Code record:

```python
from plaina.definitions import ports
from plaina.json_merge_patch import patch_definition

manifest_type = ports(operation_body)["in.manifest"]["type"]
patch_body = patch_definition(patch_code, output_type=manifest_type)
```

The keyword-only `output_type` defaults to generic JSON. A supplied type must
declare a closed object with exactly `kind` and `value`, both required, and
`kind` constrained by `{"const":"json"}`. The factory checks and detaches the
schema, preserving local `$defs` and `$ref` paths. Only the output changes;
the two inputs still accept generic JSON. Graph compatibility remains exact.

For example, capture this File and wire Capture Text through Decode JSON into
`document`. Wire editable Text through a second Decode JSON into `patch`.
Connect `value` to `in.manifest`, whose payload requires exactly a string
`message`, a closed `options` object with a string `region`, and an integer
array `values`.

```json
{"message":"inventory","options":{"obsolete":true,"region":"west"},"values":[2,3,7]}
```

Set the patch Text to `{"options":{"obsolete":null,"region":"east"}}`.
Preview the patch's `value` with `POST /api/evaluate` (`frame: null`). The
payload is `{"message":"inventory","options":{"region":"east"},"values":[2,3,7]}`.
Omitting the deletion leaves `obsolete` in place. Adding `"later":1` or
deleting `message` also fails with `invalid_result`: Runtime checks the whole
result without filtering keys or converting types. A Run on the operation
with that invalid input is rejected before admission; no provider is called.

Correct only the patch Text and submit a fresh `execution.submit` to the
operation's `run` port with `inputs: {}`. Adopt a compatible replacement with
`graph.edit` and run again with a new ID. Only those explicit runs invoke the
injected providers. After further edits or reopen, use `POST /api/read` with
`kind: execution_output`, the original execution Ref and `port: evidence` to
recover its request, capture digest, patch state revision and definition
revisions. A `command_receipt` read recovers the earlier rejection summary.
Exact command replay does not retry. Check `dispatch` and `native.status`;
reconcile unknown effects with the provider before considering another run.
The loopback reader needs no provider; the invoking Runtime needs the matching
host capabilities and exclusive workspace ownership.

## Editable request workflow

With an installed wheel, capture the actual installed `plaina.text`,
`plaina.node_library` and `plaina.json_merge_patch` source bytes using `file.create`
and `source.capture`. Pin each Code record with its source SHA-256 and
`runtime.describe()['artifact_sha256']`. Publish Text with `text_definition(code)`,
the patch with `patch_definition(code)`, and Decode JSON, Select and Encode JSON
with `node_library.node_definition(code, operation)`.

Place two independent Text instances containing the JSON document and patch from
the example. Connect each Text `value` to a Decode JSON `input`; connect the decoded
outputs to the patch's `document` and `patch` inputs. Connect patch `value` to
Select `input`, with settings `{"path":{"kind":"json","value":["options","seed"]}}`,
and to Encode JSON `input`. Current evaluation returns the complete nested result,
Select returns `{"kind":"json","value":7}`, and Encode JSON returns:

```json
{"keep":false,"new":[1,2],"options":{"seed":7,"temperature":0}}
```

Publishing, placing, connecting, editing and previewing create no occurrences or
effects. Submit `execution.submit` targeting the patch's `run` action with its
expected definition revision, `inputs: {}` and `parent: null` to retain an explicit
occurrence. This does not activate downstream consumers. Inspect the execution's
`status`, `error`, `inputs`, `outputs`, `definition` and captured `closure`: local
receipt acceptance alone does not establish success. Successful inputs retain the
exact consumed Observations, including both Text state revisions and upstream
definition revisions. The closure pins code and topology.

Change the patch Text's temperature to 1 with revision-checked
`state.compare_set`. Preview now shows temperature 1 with seed 7. Submit a fresh
command identity to retain that new result. The original occurrence still holds
temperature 0. Closing and reopening the workspace preserves both outputs;
reading an `execution_output` does not recompute it. Replaying the exact original
command identity returns its original receipt without creating an occurrence.
Reusing that identity with different arguments yields `command_conflict`.

## Correct a failed request

A malformed later member in the patch Text fails Decode JSON during Patch input
resolution. Patch admission is refused with `invalid_json` and no occurrence is
created. Explicitly running the Decode JSON producer retains a failed occurrence
with its consumed text, `invalid_result` and null outputs. Earlier valid members
never appear as partial success. A decoded later member can instead exceed the
patch leaf's depth limit, or individually valid operands can exceed its combined
request budget: Patch then retains a failed occurrence with `size_limit`, consumed
operands and null outputs. Inspect failed evidence rather than treating admission
as success. Missing or wrongly tagged inputs can also fail before admission.

Correct the producer through `state.compare_set`, preview the complete result,
and submit a fresh command identity. The earlier failure and original command
receipt remain readable after reopen. Replaying the failed command does not apply
the correction. Runtime admission may reject oversized values earlier; these
independent bounds must not be bypassed.

## Verification

From this checkout, build a wheel from a temporary source copy and install it
with `python -I -m pip install --no-index --no-deps --no-compile --target
<task-target> <actual-wheel>`. Build with `python -I -m pip wheel --no-index
--no-deps --no-build-isolation --wheel-dir <task-wheels> <task-source>`.
Keep the disposable copy, build, target and pytest directories in the assigned
scratch directory. Set `PYTHONPATH` to the installed target, then run:

```powershell
python -B -m pytest tests/test_json_merge_patch.py tests/test_workflow_manifest_patch.py -q -p no:cacheprovider
```

The suite independently compares shipped source bytes and wheel artifact identity
with the candidate, captures installed code through FileStore, and exercises the
editable workflow, complete results, code/topology pins, correction, replay and
real workspace close/reopen. It also executes the helper example above against
the installed wheel. The closed-wire tests use real loopback HTTP and SQLite
with deterministic providers, not a live external service. Do not install the
candidate into the shared dependency cache or use an editable install for this
evidence. See [development](development.md).
