# Rename literal request fields simultaneously

`plaina.json_rename` changes the top-level vocabulary of a complete supplied
request. Unspecified fields and every complete value survive unchanged.

```python
from plaina.json_rename import rename_fields

request = {"prompt": "Review", "options": {"temperature": -0.0}, "keep": False}
names = {"prompt": "input", "options": "parameters"}
assert rename_fields(request, names) == {
    "input": "Review", "parameters": {"temperature": -0.0}, "keep": False}
assert rename_fields({"a": 1, "b": 2}, {"a": "b", "b": "a"}) == {"b": 1, "a": 2}
```

## Simultaneous literal mapping

`rename_fields(value, names)` requires two built-in JSON objects (`dict`), each
with at most 1024 members. Each mapping key must select an existing top-level
field, and each destination must be a built-in strict-Unicode string. Final
names must be unique. Swaps and longer cycles are valid because all destinations
are evaluated simultaneously. `{"a":"b"}` against `{"a":1,"b":2}` fails with
`invalid_selection`: unrenamed `b` already owns that final name. Two sources
mapping to the same destination also fail. Missing sources, including later
entries, refuse the entire operation. No prefix result or mutation occurs.

An empty map and identity mappings are validated detached no-ops. Empty names,
dots, slashes, `__proto__`, Unicode and control characters are literal names.
Names are not normalized, interpreted as paths or dereferenced. Values are not
merged, selected, omitted or overlaid; reference-shaped data stays opaque data
with no authority change. Integer/float types and positive/negative floating
zero survive. Nested aliases are detached from the inputs, from one another and
from subsequent returned observations.

The direct helper preserves source-member positions under replacement names.
Runtime may canonicalize object order; Runtime object ordering is not promised.

## Validation and limits

Before renaming, the entire combined `{"input": value, "names": names}` is
validated and detached using public `Limits(max_bytes=65536, max_depth=16,
max_values=16384)`. This includes unlisted fields and every mapping value, even
for empty/identity maps. The complete output `{"kind":"json","value": result}`
is validated under the same limits. UTF-8 wrapper bytes, punctuation, container
levels and value occurrences (including keys) count. Bounds are inclusive;
one over refuses. Expanded destination bytes count toward the output budget.
Runtime's existing admission, observation and execution bounds remain unchanged
and may refuse a request earlier.

All helper failures are fixed payload-free `ApiError` records with message
`Literal JSON field renaming rejected the request` and empty `refs`/`evidence`:

| Code | Meaning |
| --- | --- |
| `invalid_command` | Wrong shapes/types, subclasses, cycles, nonfinite numbers or unsupported JSON |
| `invalid_utf8` | Invalid Unicode anywhere in the combined request |
| `size_limit` | Member count, combined bytes/depth/values, integer conversion or tagged output excess |
| `invalid_selection` | Missing source or duplicate final name |

## Capture and compose

Capture the actual installed `plaina.json_rename` source using FileStore's public
`file.reference` (or UTF-8 `file.create`) and `source.capture` commands. Construct
Code with the capture reference, source SHA256 and the host's non-null
`describe()['artifact_sha256']`. `rename_definition(code)` detaches Code and
selects `execute_rename`. Publish using `definition.put`, then place and wire
using `graph.edit`. Source digest and installed artifact mismatches remain real
Runtime refusals. See [Runtime](runtime.md), [files](files.md) and
[node library](node-library.md).

The ordinary retained Python leaf has required one-value `input` and `names`
ports and one-value output `value`, all using the existing generic tagged-JSON
schema `{"kind":"json","value":...}` with unrestricted payload schema. Shape
and selection rules are checked when consumed. There are no defaults; state is
an empty object. Execution is `pure` with `effects=[]`. Its single `run` action
has cardinality one and null schema. `execute_rename(context, inputs)` receives
Runtime Observations (`{"value": envelope, "sources": [...]}`) and returns
`{"value": result_envelope}`. No registry, special runner or Runtime command is
needed.

Compose two independently editable Text nodes, each followed by Decode JSON:

| Producer | Text |
| --- | --- |
| Request | `{"prompt":"Review","options":{"temperature":-0.0},"keep":false}` |
| Names | `{"prompt":"input","options":"parameters"}` |

Connect their decoded outputs to Rename's `input` and `names`. Connect Rename's
output independently to Select with `path=["input"]` and to Encode JSON.
Select yields tagged JSON `"Review"`; Encode JSON yields text:

```json
{"input":"Review","keep":false,"parameters":{"temperature":-0.0}}
```

Construction, publication, placement, wiring, producer edits and repeated
`evaluate` previews create zero execution occurrences and leave retained evidence,
source bytes and connected sink bytes unchanged. A connection makes a value
available; a connected consumer remains inactive until deliberately run.

## Retain, correct and reopen

Submit `execution.submit` to Rename's `run` using a fresh command ID, its current
`expected_definition` revision, `inputs: {}` and `parent: null`. Inspect the
receipt's execution reference. Transformation success requires `status:
"succeeded"`, the exact output, captured code identity and ordered consumed
Observations with actual state/definition revisions; local acceptance alone is
insufficient. Only the deliberately submitted occurrence is retained.

Read its saved value using:

```python
{"kind": "execution_output", "execution": execution_ref, "port": "value"}
```

Edit either Text through `state.compare_set`, supplying `instance`, the current
`expected_revision` and complete `value: {"text": ...}`. Change only the Names
Text to `{"prompt":"keep"}`: a preview refuses `invalid_selection`, and an
explicit run is accepted then recorded `failed` with null outputs and exact
consumed evidence. Correct only Names to the original map and deliberately run
with a **fresh command ID**. The old failed occurrence remains failed. Request
Text edits similarly affect fresh previews and new explicit runs.

Missing inputs and wrong tagged envelopes are rejected before admission with
no transformation evaluation or occurrence. Admissible generic tagged payloads
with wrong object/map shapes, collisions, missing sources or leaf budget excess
fail during the leaf run. Do not bypass Runtime's stricter admission to create a
failure. Correction never retries old accepted work automatically.

After closing and reopening the real workspace, original saved output and
consumed evidence remain exact. Saved-output reads and replay of accepted
commands evaluate neither Rename nor its upstream producers and add no
occurrences or sink effects. Conflicting reuse of a command ID remains
`command_conflict`. Separately submitting a connected sink is a distinct effect.

## Verification

`tests/test_json_rename.py` uses literal expected objects/wires, independent
numeric type/sign checks, real FileStore captures, complete SQLite table
preimages, source/digest/artifact identity, actual close/reopen and a real
source/value-connected scratch-file sink. It builds and installs only in an
isolated temporary target, compares installed module bytes to candidate bytes
and requires non-null Runtime artifact identity. Behavioral tests must use an
isolated installed candidate on `PYTHONPATH`; source-tree imports refuse.

From the checkout, with that isolated target on `PYTHONPATH`, run:

```powershell
C:/wt/.venvs/f6b544f6baafc7423dd9/Scripts/python.exe -B -m pytest tests/test_json_rename.py tests/test_json_pick.py tests/test_json_entries.py tests/test_json_update.py tests/test_node_library.py tests/test_serialization.py tests/test_definitions.py -q -p no:cacheprovider
```
