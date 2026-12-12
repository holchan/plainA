# Splice an ordered JSON array

`plaina.json_splice.splice_values(values, start, delete_count, items)` replaces
exactly one contiguous segment. Indices are zero based. Inserted arrays remain
members; duplicates, nested values, opaque reference objects, null, false, integer
and floating point representations retain their meaning. Inputs are never mutated,
and even a no-op returns detached containers.

```python
from plaina.json_splice import splice_values

values = ["system", {"role": "user", "text": "draft"}, None, False, "tail"]
items = [{"role": "user", "text": "final"}, {"role": "assistant", "text": "ok"}]
assert splice_values(values, 1, 2, items) == [
    "system", {"role": "user", "text": "final"},
    {"role": "assistant", "text": "ok"}, False, "tail"]
assert splice_values(["a", "b"], 1, 0, ["x"]) == ["a", "x", "b"]
assert splice_values(["a", "b"], 0, 1, []) == ["b"]
assert splice_values(["a"], 1, 0, [["nested"]]) == ["a", ["nested"]]
assert splice_values([], 0, 0, []) == []
```

`values` and `items` must be built-in lists of at most 1024 members each. Selectors
must be built-in nonnegative integers of at most 256 bits; booleans and subclasses
are refused. `start <= len(values)` and `delete_count <= len(values) - start` are
required. Appending uses `start == len(values)` and zero deletion. Ranges never
clamp, wrap, pad or create positions. The result must contain at most 1024 members.

The entire combined object
`{"input": values, "start": start, "delete_count": delete_count, "items": items}`
is validated and detached before transformation, including removed and untouched
members. Public `Limits(max_bytes=65536, max_depth=16, max_values=16384)` apply to
that object and the complete output `{"kind":"json","value":result}`. These are
inclusive compact strict UTF-8 JSON byte, container depth and value occurrence
limits. Keys count as values. The combined request is normally the tighter
serialization budget, since splicing removes its selector fields and never nests
the inserted members deeper. Runtime's existing public-record, preview and retained
execution budgets also apply unchanged. No partial or truncated result is returned.

Errors use the fixed payload-free message `JSON splice request rejected`:

| Code | Meaning |
| --- | --- |
| `invalid_command` | Wrong operand family, negative/non-integer selector, unsupported or cyclic JSON |
| `invalid_selection` | A well-formed range cannot select that segment |
| `invalid_utf8` | Non-scalar Unicode |
| `size_limit` | Member, selector-bit, combined request or output resource budget exceeded |

## Compose and retain

Capture the installed `json_splice.py` source using ordinary `file.reference` and
`source.capture` commands. Supply its capture reference, SHA-256, installed Runtime
artifact SHA-256 and an entrypoint in a public Code record to
`splice_definition(code)`. This returns a detached ordinary pure definition with
`effects=[]`, empty object state, no defaults, and selects `execute_splice`.
Construction performs no reads, registration or evaluation; `definition.put`
validates source digest and artifact identity before placement.

Required single value inputs are `input`, `start`, `delete_count`, `items`, each
with the existing generic JSON envelope `{"kind":"json","value":...}`. Output
`value` uses that same envelope. Payload families are checked at consumption so
ordinary generic JSON producers can connect without changing schema compatibility.
The single `run` action has a null schema. Text consumers still use
`{"kind":"text","value":"..."}`; existing UTF-8 octet consumers use JSON arrays
of integer octets. Splice adds no conversions or special Runtime commands.

For an editable request, connect Text containing
`["system",{"role":"user","text":"draft"},null,false,"tail"]` to existing
Decode JSON, then Splice. Drive `start=1`, `delete_count=2` and the example `items`
from ordinary state-bearing JSON producers. Connect Splice to existing Select with
`path=[1,"text"]` to obtain `final`, and separately to Encode JSON to obtain the
complete revised array. These are ordinary public definitions and current-value
connections; consumers remain inactive until deliberately run.

Publication, placement, wiring, revision-checked `state.compare_set` edits and
successful/refused previews create no occurrences or sink effects. Submit
`execution.submit` to Splice's `run`, with a fresh command ID, expected definition
revision, inputs (or wired producers), and `parent=null` to retain one occurrence.
Read its status and outputs: an accepted receipt alone does not prove success.
The succeeded occurrence saves the exact revised array and ordered consumed
Observations, including producer state/definition revisions. Its captured closure
pins the code/source identity. Read it using `runtime.read` with
`{"kind":"execution_output","execution":receipt["refs"]["execution"],"port":"value"}`.

For example, `start=6` against the five-member fixture is an impossible range.
If its tagged operands pass admission, the locally accepted occurrence finishes
failed with `invalid_selection` and null outputs. Correct the same producer to
`start=1` using `state.compare_set` with its current revision, then submit a fresh
command ID. The failed occurrence remains evidence. Missing inputs and wrong tags
instead refuse before admission, creating no occurrence. Malformed JSON payload
families that fit generic JSON admission fail at the actual splice boundary.

Close and reopen the workspace to read the original saved result and consumed
evidence independently of subsequent edits. Reading saved outputs and replaying the
original accepted command do not reevaluate Splice or its producers, create another
occurrence, or activate consumers. Reusing an ID with different arguments returns
`command_conflict`; replaying a failed accepted command does not retry it.

`tests/test_json_splice.py` builds the candidate wheel in task-owned temporary
directories, installs with `--target`, checks installed source bytes and non-null
artifact identity, and exercises real FileStore, Runtime, SQLite and scratch sinks.
Run it with the isolated candidate target on `PYTHONPATH`, together with
`tests/test_node_library.py tests/test_serialization.py tests/test_definitions.py`,
using `python -B -m pytest ... -q -p no:cacheprovider`. It does not install into the
shared dependency environment.
