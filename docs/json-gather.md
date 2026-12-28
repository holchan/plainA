# Gather JSON members by position or key

Use `plaina.json_gather.gather_values(values, indices)` to prepare selected report
rows or batch items. Positions are zero based. Their supplied order and deliberate
repetitions are preserved:

```python
from plaina.json_gather import gather_values

gather_values([{"id": "a"}, None, False, {"id": "b"}], [3, 0, 3, 1])
# [{"id": "b"}, {"id": "a"}, {"id": "b"}, None]
```

An empty selection returns `[]`, including for an empty source. Every selected
position must exist: selecting `[0]` from `[]`, or `[0, 4]` from four members,
rejects the whole request. No partial selection is returned. Nested selected
members are independent copies of caller data and of each repeated selection.
Null, booleans, integer/float types, signed zero and Unicode text are preserved.
Reference-shaped objects remain literal data; nothing is dereferenced.

Both arguments must be built-in lists with at most 1024 members each. Positions
must be built-in nonnegative integers with at most 256 bits. Booleans, negative
positions, floats and subclasses are refused. A valid-width position such as
`(1 << 256) - 1` fails selection without indexing or truncating it.

The complete combined `{"values": values, "indices": indices}` request and the
complete tagged `{"kind": "json", "value": result}` output each use public
serialization limits of 65536 UTF-8 bytes, 16 container levels and 16384 value
occurrences. Wrapper fields count. Repeating a large member can exceed the output
budget even when the request fits. Unselected members are validated, even for an
empty selection. Cycles, unsupported types, nonfinite numbers and invalid Unicode
are refused. Callers must not mutate inputs during validation.

Failures are payload-free `ApiError` records with the fixed message
`JSON gather request rejected`:

| Code | Meaning and correction |
| --- | --- |
| `invalid_command` | Supply built-in JSON lists and nonnegative integer positions; remove unsupported values, subclasses, cycles or nonfinite numbers. |
| `invalid_selection` | Every position must be less than the source array length. |
| `invalid_utf8` | Replace invalid Unicode scalar text, including object keys in unused members. |
| `size_limit` | Reduce operand lengths, integer width, combined request size/depth/value count or expanded output. |

## Compose and retain a report

`gather_definition(code)` declares an ordinary stateless pure Python leaf with
`effects=[]`, empty defaults, empty object state and a single null `run` action.
It detaches the caller's Code record and sets its entrypoint to `execute_gather`.
Both required single-value inputs, `input` and `indices`, and output `value` use
the existing generic tagged JSON schema. Thus decoded arrays and computed index
arrays can connect directly. The generic schema admits well-tagged nonarrays to
semantic validation; array restrictions belong to the leaf.

Capture the actual installed module bytes through FileStore's `file.create` and
`source.capture` commands. Supply the capture reference, source SHA-256, actual
installed wheel artifact SHA-256 and entrypoint in Code. Publish Gather through
`definition.put`. Text uses `plaina.definitions.text_definition`; Decode JSON and
Encode JSON use `plaina.node_library.node_definition(code, "decode_json")` and
`node_definition(code, "encode_json")`, with their own captured module bytes.
See [runtime](runtime.md) and [files](files.md) for the public command records.

Place the definitions with `graph.edit` `add` edits, then `connect` each `value`
output to the named input:

```text
Text (rows)    -> Decode JSON -> Gather.input
Text (indices)-> Decode JSON -> Gather.indices
                               Gather.value -> Encode JSON.input
```

Set the row Text state to
`{"text":"[{\"id\":\"a\"},null,false,{\"id\":\"b\"}]"}` and the index Text
state to `{"text":"[3,0,3,1]"}`. Preview Gather with
`runtime.evaluate({"node": gather_node, "port": "value"})`; it returns the
selected array above. Encode JSON previews the exact text
`[{"id":"b"},{"id":"a"},{"id":"b"},null]`. Construction, publication, placement,
wiring, settings/state editing and previews create zero executions.

Deliberately retain Gather's selected report:

```python
args = {
    "target": {"node": gather_node, "port": "run"},
    "expected_definition": gather_definition_revision,
    "inputs": {}, "parent": None,
}
receipt = runtime.invoke({"id": "selected-report", "op": "execution.submit", "args": args})
request = {"kind": "execution_output", "execution": receipt["refs"]["execution"], "port": "value"}
saved = runtime.read(request)
```

Inspect the occurrence's status before treating it as successful. One deliberate
Gather run retains its exact resolved inputs, state/definition revisions, pinned
code sources and result; it does not run the consumer. Runtime budgets remain
unchanged. To retain the formatted text itself, deliberately submit Encode JSON's
own `run` action.

Edit the row Text with `state.compare_set`, using its current state revision, to
`[{"id":"revised"},null,false,{"id":"new"}]`. A fresh Gather submission returns
`[{"id":"new"},{"id":"revised"},{"id":"new"},null]`. The original occurrence
remains unchanged after closing and reopening the workspace. Replaying an exact
accepted command ID and arguments returns the original receipt without evaluation
or another occurrence. Use a fresh ID for a deliberate new result.

For failure recovery, edit index Text to `[0,4]` and deliberately submit Gather.
This well-tagged semantic failure is retained with `invalid_selection` and null
outputs. Correct index Text to `[2,1]` and submit a fresh command ID to retain
`[false,null]`. The failed occurrence and original command receipt remain readable
after reopen. Missing required inputs or wrong tags are rejected before admission
and create no occurrence. Correct those inputs before submitting again.

## Order a report by captured IDs

Use `gather_keys(index, keys)` when discovery order may change. Index the complete
records by ID, then select in the order of an independently editable manifest:

```python
from plaina.json_gather import gather_keys
from plaina.json_index import index_records
from plaina.json_projection import project_values

records = [{"id": "z", "n": 2}, {"id": "a", "n": 3}]
keys = ["a", "z", "a"]
batch = gather_keys(index_records(records, ["id"]), keys)
assert project_values(batch, ["n"]) == [3, 2, 3]
```

`index` must be a built-in object (dict) with at most 1024 members. `keys` must
be a built-in list of at most 1024 built-in strings. Keys are literal: `"0"`,
`"a.b"` and `"a/b"` are names, not positions or paths. No case folding or Unicode
normalization occurs. A present null is selected; repeats are independent copies.
The same byte, depth and value limits apply to the entire `{"index": index,
"keys": keys}` request, including ignored data, and separately to the tagged
result. The leaf also checks the complete input Observations, including sources.

Publish `key_gather_definition(code)` from the same captured module as positional
Gather. It has the same pure, stateless contract and `run` action, with generic
tagged JSON inputs `index` and `keys` and output `value`. Wire two captured text
readers through separate Decode JSON placements:

```text
records -> Decode JSON -> Index (path ["id"]) -> Gather.index
IDs     -> Decode JSON -----------------------> Gather.keys
Gather.value -> Project (path ["n"]) -> Object (key "values") -> Merge.items[0]
                      Object (key "message", input "ordered") -> Merge.items[1]
Merge.value -> immediate report.in.manifest
```

Preview Merge with `/api/evaluate`: reversing the records and selecting a new
records capture still gives `{"message":"ordered","values":[3,2,3]}`. Gather
never searches files or starts jobs. Only an explicit report run with the
[example provider](external-workflow.md) bound and `approved: true` sends the
request. The deterministic fixture reports total `8`. Reopen and read the
execution's `evidence` port via `/api/read` to recover the original ordered
request and its capture and definition revisions, even after later edits.

An absent ID anywhere rejects the whole batch with `invalid_selection`. Preview
creates no execution; submitting the downstream report fails before dispatch.
An explicit Gather run retains the failure with no output. Capture corrected IDs,
point the IDs reader at that capture and submit a fresh command. Replaying an
identical command only recovers its original receipt. If an external effect is
unknown, reconcile it before sending again; a new capture does not settle it.

## Focused installed-candidate check

From the repository root, copy `src`, `pyproject.toml`, `README.md` and
`MANIFEST.in` into an owned scratch source directory, build its wheel with the
configured dependency interpreter, and install only into an isolated target:

```powershell
& $python -I -m pip wheel --no-index --no-deps --no-build-isolation --wheel-dir $wheels $source
& $python -I -m pip install --no-index --no-deps --no-compile --target $target $wheel
$env:PYTHONPATH = $target
& $python -B -m pytest tests/test_json_gather.py tests/test_workflow_key_gather.py -q -p no:cacheprovider
```

Here `$python` is the configured CPython 3.13+ interpreter; all other variables
refer to owned scratch paths in the assigned temporary directory.
Never install into the shared dependency cache. The focused tests verify the real
artifact hash and matching installed module bytes before exercising the literal
limits, graph, retention, reopen, replay and failure recovery described above.
